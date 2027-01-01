#!/usr/bin/env python3
"""Packet-level radiotap 3D RF tomography pipeline for Ghost Deck (TB-X704V).

Ingests high-rate (10-50 Hz) IEEE 802.11 management and data frames with
radiotap headers from a local monitor-mode interface (``mon0`` on USB AR9271
``ATH9K_HTC`` or ``wlan0`` under ``prima con_mode=4``) or offline radiotap
``.pcap`` captures, and reconstructs a configurable 3D occupancy voxel grid
around the stationary tablet.

Multi-radio fusion (read-only lab adapters):
- **Wi-Fi radiotap (primary)**: Per-transmitter 10-50 Hz sliding windows
  extracting multipath fading variance, fading energy, and Doppler-proxy RSSI
  slew rate, projected into 3D voxels via an ellipsoidal Fresnel-zone model.
- **IMU gravity/heading (``sensor_probe``)**: Anchors link geometry to the
  gravity-leveled, heading-aligned room frame and verifies tablet stationarity.
- **LTE dual-antenna RSSI (``lte_phy_tap`` ``0xB112``)**: Combines certified
  ``rssi_ant0_dbm`` and optional ``rssi_ant1_uncertified_dbm`` variance and
  cross-antenna differential perturbation as near-field voxel evidence.
- **RTL-SDR ambient power bins (``rtl_sdr``)**: Incorporates per-bin ambient
  RF power perturbation when live and fresh.

Guardrails:
- **ZERO-MOCK**: Pure stdlib binary radiotap + 802.11 MAC + PCAP parsing.
  Never fabricates packets, RSSI, IMU attitude, or occupancy. Missing or
  non-radiotap monitor interfaces degrade cleanly to ``STANDBY`` with a
  structured reason.
- **OFFLINE-FIRST**: Python 3 standard library only; zero external dependencies
  and zero network calls.
- **LAB-ISOLATED**: Persists state, baselines, events, and lockfiles strictly
  under ``/data/local/lab/rf_tomography_3d/`` via ``deck/lab/runtime.py``.
  Never touches production ``rf.db``, ``deck_watchdog.sh``, or port 8400.
"""

from __future__ import annotations

import argparse
import collections
import dataclasses
import errno
import hashlib
import json
import math
import os
import signal
import stat
import struct
import sys
import time
from typing import (
    Any,
    Deque,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)

try:
    from deck.lab.prima_con_mode import (
        read_text_no_symlink,
        sysfs_iface_type_path,
        validate_interface_name,
    )
    from deck.lab.rf_room_map import (
        BAND_24GHZ,
        BAND_5GHZ,
        BAND_WEIGHT_24GHZ,
        BAND_WEIGHT_5GHZ,
        BAND_WEIGHT_UNKNOWN,
        DEFAULT_LTE_DIR,
        DEFAULT_LTE_STATE_FILE,
        DEFAULT_RTL_DIR,
        DEFAULT_SENSOR_JSONL_FILE,
        DEFAULT_SENSOR_STATE_FILE,
        classify_band,
        parse_ts_epoch,
        read_rtl_sdr_adapter,
        read_sensor_orientation_adapter,
    )
    from deck.lab.runtime import (
        DEFAULT_JSONL_BACKUPS,
        DEFAULT_MAX_JSONL_BYTES,
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_dir,
        lab_runtime_path,
        load_json_opt,
        load_jsonl,
        utc_iso,
        write_json_atomic,
    )
    from deck.lab.validation import (
        argparse_bounded_float,
        argparse_positive_float,
        require_bounded_float,
        require_finite_float,
        require_int,
        require_non_negative_float,
        require_positive_float,
    )
    from deck.lab.wifi_monitor_probe import (
        ARPHRD_IEEE80211_RADIOTAP,
        DEFAULT_SYS_NET_DIR,
        RADIOTAP_FLAG_BADFCS,
        RadiotapFrame,
        RawPacketSource,
        parse_radiotap_frame,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.insert(0, _lab_dir)
    from prima_con_mode import (  # type: ignore
        read_text_no_symlink,
        sysfs_iface_type_path,
        validate_interface_name,
    )
    from rf_room_map import (  # type: ignore
        BAND_24GHZ,
        BAND_5GHZ,
        BAND_WEIGHT_24GHZ,
        BAND_WEIGHT_5GHZ,
        BAND_WEIGHT_UNKNOWN,
        DEFAULT_LTE_DIR,
        DEFAULT_LTE_STATE_FILE,
        DEFAULT_RTL_DIR,
        DEFAULT_SENSOR_JSONL_FILE,
        DEFAULT_SENSOR_STATE_FILE,
        classify_band,
        parse_ts_epoch,
        read_rtl_sdr_adapter,
        read_sensor_orientation_adapter,
    )
    from runtime import (  # type: ignore
        DEFAULT_JSONL_BACKUPS,
        DEFAULT_MAX_JSONL_BYTES,
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_dir,
        lab_runtime_path,
        load_json_opt,
        load_jsonl,
        utc_iso,
        write_json_atomic,
    )
    from validation import (  # type: ignore
        argparse_bounded_float,
        argparse_positive_float,
        require_bounded_float,
        require_finite_float,
        require_int,
        require_non_negative_float,
        require_positive_float,
    )
    from wifi_monitor_probe import (  # type: ignore
        ARPHRD_IEEE80211_RADIOTAP,
        DEFAULT_SYS_NET_DIR,
        RADIOTAP_FLAG_BADFCS,
        RadiotapFrame,
        RawPacketSource,
        parse_radiotap_frame,
    )

# ---------------------------------------------------------------------------
# Constants & Defaults
# ---------------------------------------------------------------------------

MODULE_NAME = "rf_tomography_3d"
DEFAULT_IFACE = "mon0"

DEFAULT_LAB_DIR = str(lab_runtime_dir(MODULE_NAME))
DEFAULT_STATE_FILE = str(lab_runtime_path(MODULE_NAME, "tomography_state.json"))
DEFAULT_EVENTS_FILE = str(lab_runtime_path(MODULE_NAME, "tomography_events.jsonl"))
DEFAULT_BASELINE_FILE = str(lab_runtime_path(MODULE_NAME, "tomography_baseline.json"))
DEFAULT_LOCKFILE = str(lab_runtime_path(MODULE_NAME, "rf_tomography_3d.lock"))

# Status & structured STANDBY reasons
STATUS_LIVE = "LIVE"
STATUS_STANDBY = "STANDBY"

OCCUPANCY_STANDBY = "STANDBY"
OCCUPANCY_CALIBRATING = "CALIBRATING"
OCCUPANCY_EMPTY = "EMPTY"
OCCUPANCY_OCCUPIED = "OCCUPIED"

REASON_OK = "OK"
REASON_MONITOR_INTERFACE_MISSING = "MONITOR_INTERFACE_MISSING"
REASON_MONITOR_INTERFACE_NOT_RADIOTAP = "MONITOR_INTERFACE_NOT_RADIOTAP"
REASON_MONITOR_INTERFACE_UNSAFE_SYMLINK = "MONITOR_INTERFACE_UNSAFE_SYMLINK"
REASON_MONITOR_INTERFACE_INVALID = "MONITOR_INTERFACE_INVALID"
REASON_RAW_SOCKET_UNAVAILABLE = "RAW_SOCKET_UNAVAILABLE"
REASON_PCAP_INVALID = "PCAP_INVALID"
REASON_PCAP_UNSAFE_SYMLINK = "PCAP_UNSAFE_SYMLINK"
REASON_PCAP_NOT_RADIOTAP = "PCAP_NOT_RADIOTAP"
REASON_NO_RADIOTAP_FRAMES = "NO_RADIOTAP_FRAMES_OBSERVED"

# High-rate sliding window defaults (10-50 Hz per specification)
MIN_TARGET_HZ = 10.0
MAX_TARGET_HZ = 50.0
DEFAULT_TARGET_HZ = 20.0
DEFAULT_WINDOW_S = 2.0
DEFAULT_SHORT_WINDOW_S = 0.5
DEFAULT_MIN_SAMPLES = 4
DEFAULT_BASELINE_MIN_SAMPLES = 15
DEFAULT_BASELINE_CONVERGENCE_DRIFT = 0.35
DEFAULT_MAX_TX_AGE_S = 15.0
DEFAULT_MAX_TRANSMITTERS = 128
DEFAULT_MAX_SAMPLES_PER_TX = 512

# Physical / numerical floors
DEFAULT_VAR_FLOOR_DBM2 = 0.25
DEFAULT_STD_FLOOR_DBM = 0.5
DEFAULT_DOPPLER_FLOOR_DB_PER_S = 1.0
DEFAULT_FADING_FLOOR_DBM2 = 0.25
SPEED_OF_LIGHT_MPS = 299_792_458.0

# 3D room voxel grid defaults
DEFAULT_ROOM_X_M = 6.0
DEFAULT_ROOM_Y_M = 6.0
DEFAULT_ROOM_Z_M = 3.0
DEFAULT_GRID_NX = 6
DEFAULT_GRID_NY = 6
DEFAULT_GRID_NZ = 3
MAX_GRID_AXIS = 32
DEFAULT_PRIOR_OCCUPANCY = 0.05
DEFAULT_OCCUPANCY_THRESHOLD = 0.50
DEFAULT_VOXEL_EWMA_ALPHA = 0.35

# Capture & persistence defaults
DEFAULT_DURATION_S = 30.0
MAX_DURATION_S = 600.0
DEFAULT_POLL_TIMEOUT_S = 0.05
DEFAULT_ADAPTER_MAX_AGE_S = 60.0
DEFAULT_LTE_VAR_THRESHOLD = 1.5
DEFAULT_LTE_DIFF_THRESHOLD_DB = 2.0
DEFAULT_RTL_VAR_THRESHOLD = 1.5
DEFAULT_MAX_TILT_DELTA_DEG = 8.0

# PCAP constants
DLT_IEEE802_11_RADIO = 127
_PCAP_MAGIC_USEC_LE = 0xA1B2C3D4
_PCAP_MAGIC_USEC_BE = 0xD4C3B2A1
_PCAP_MAGIC_NSEC_LE = 0xA1B23C4D
_PCAP_MAGIC_NSEC_BE = 0x4D3CB2A1
MAX_PCAP_FILE_BYTES = 100 * 1024 * 1024  # 100 MiB safety bound
MAX_PCAP_PACKET_BYTES = 65535

# Explicitly tracked on-device validation items for TB-X704V
UNVERIFIED_ON_DEVICE_ASSUMPTIONS: Tuple[str, ...] = (
    "Live high-rate (10-50 Hz) radiotap packet capture on USB AR9271 (ATH9K_HTC, "
    "mon0) requires Tier-1 MODULES=y kernel with ath9k_htc.ko and on-device validation.",
    "Live prima con_mode=4 monitor-mode packet cadence and per-packet antenna signal "
    "calibration on TB-X704V kernel 3.18.140 require on-device validation.",
    "Dual-antenna LTE 0xB112 offset-22 (rssi_ant1_uncertified_dbm) spatial diversity "
    "correlation with Wi-Fi 3D Fresnel perturbations requires controlled room walk testing.",
)


# ---------------------------------------------------------------------------
# Pure Math & Helper Utilities
# ---------------------------------------------------------------------------


def _coerce_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _sigmoid(x: float) -> float:
    clamped = max(-40.0, min(40.0, float(x)))
    return 1.0 / (1.0 + math.exp(-clamped))


def _logit(p: float) -> float:
    clamped = max(1e-6, min(1.0 - 1e-6, float(p)))
    return math.log(clamped / (1.0 - clamped))


def _sample_mean_var(values: Sequence[float]) -> Tuple[float, float]:
    n = len(values)
    if n == 0:
        return 0.0, 0.0
    mean = sum(values) / n
    if n < 2:
        return mean, 0.0
    var = sum((v - mean) ** 2 for v in values) / (n - 1)
    return mean, max(0.0, var)


def _rotation_matrix_body_to_world(
    roll_deg: float,
    pitch_deg: float,
    heading_deg: float,
) -> Tuple[Tuple[float, float, float], Tuple[float, float, float], Tuple[float, float, float]]:
    """Build 3x3 right-handed rotation matrix from tablet body_flu frame to room world frame.

    Convention (matching ``deck/lab/sensor_probe/fusion.py``):
      - roll: rotation about +X (forward)
      - pitch: rotation about +Y (left)
      - heading: clockwise compass bearing from North (+X -> East is +90 deg),
        so yaw about +Z (up) is ``-heading_rad``.
    """
    r = math.radians(roll_deg)
    p = math.radians(pitch_deg)
    y = math.radians(-heading_deg)

    cr, sr = math.cos(r), math.sin(r)
    cp, sp = math.cos(p), math.sin(p)
    cy, sy = math.cos(y), math.sin(y)

    # R = Rz(y) @ Ry(p) @ Rx(r)
    return (
        (cy * cp, cy * sp * sr - sy * cr, cy * sp * cr + sy * sr),
        (sy * cp, sy * sp * sr + cy * cr, sy * sp * cr - cy * sr),
        (-sp, cp * sr, cp * cr),
    )


def _mat3_mul_vec3(
    mat: Tuple[Tuple[float, float, float], Tuple[float, float, float], Tuple[float, float, float]],
    vec: Tuple[float, float, float],
) -> Tuple[float, float, float]:
    vx, vy, vz = vec
    return (
        mat[0][0] * vx + mat[0][1] * vy + mat[0][2] * vz,
        mat[1][0] * vx + mat[1][1] * vy + mat[1][2] * vz,
        mat[2][0] * vx + mat[2][1] * vy + mat[2][2] * vz,
    )


def _vec3_dist(a: Tuple[float, float, float], b: Tuple[float, float, float]) -> float:
    dx = a[0] - b[0]
    dy = a[1] - b[1]
    dz = a[2] - b[2]
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def _band_weight(freq_mhz: Optional[int]) -> float:
    band = classify_band(freq_mhz)
    if band == BAND_5GHZ:
        return BAND_WEIGHT_5GHZ
    if band == BAND_24GHZ:
        return BAND_WEIGHT_24GHZ
    return BAND_WEIGHT_UNKNOWN


def _wavelength_m(freq_mhz: Optional[int]) -> float:
    if freq_mhz is None or freq_mhz <= 0:
        return SPEED_OF_LIGHT_MPS / 2.437e9
    return SPEED_OF_LIGHT_MPS / (float(freq_mhz) * 1e6)


# ---------------------------------------------------------------------------
# Monitor Interface Availability & Safety Check
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class MonitorInterfaceStatus:
    """Structured availability status for a Linux radiotap monitor interface."""

    available: bool
    status: str
    reason: str
    iface: str
    arphrd_type: Optional[int] = None
    detail: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "available": self.available,
            "status": self.status,
            "reason": self.reason,
            "iface": self.iface,
            "arphrd_type": self.arphrd_type,
            "detail": self.detail,
        }


def check_monitor_interface(
    iface: str = DEFAULT_IFACE,
    *,
    sys_net_dir: Union[str, os.PathLike[str]] = DEFAULT_SYS_NET_DIR,
) -> MonitorInterfaceStatus:
    """Verify that ``iface`` exists in sysfs and reports ``ARPHRD_IEEE80211_RADIOTAP`` (803).

    Fails closed to ``STANDBY`` with a structured reason if the interface name
    is invalid, the sysfs path is a symlink, the interface is absent, or its
    link type is not radiotap monitor mode.
    """
    try:
        clean_iface = validate_interface_name(iface, name="iface")
    except ValueError as exc:
        return MonitorInterfaceStatus(
            available=False,
            status=STATUS_STANDBY,
            reason=REASON_MONITOR_INTERFACE_INVALID,
            iface=str(iface),
            arphrd_type=None,
            detail=str(exc),
        )

    try:
        type_path = sysfs_iface_type_path(sys_net_dir, clean_iface)
    except ValueError as exc:
        return MonitorInterfaceStatus(
            available=False,
            status=STATUS_STANDBY,
            reason=REASON_MONITOR_INTERFACE_INVALID,
            iface=clean_iface,
            arphrd_type=None,
            detail=str(exc),
        )

    raw_text, read_err = read_text_no_symlink(type_path)
    if read_err is not None:
        if read_err.startswith("UNSAFE_SYMLINK:"):
            return MonitorInterfaceStatus(
                available=False,
                status=STATUS_STANDBY,
                reason=REASON_MONITOR_INTERFACE_UNSAFE_SYMLINK,
                iface=clean_iface,
                arphrd_type=None,
                detail=read_err,
            )
        return MonitorInterfaceStatus(
            available=False,
            status=STATUS_STANDBY,
            reason=REASON_MONITOR_INTERFACE_MISSING,
            iface=clean_iface,
            arphrd_type=None,
            detail=read_err,
        )

    try:
        iface_type = int((raw_text or "").strip(), 0)
    except ValueError:
        return MonitorInterfaceStatus(
            available=False,
            status=STATUS_STANDBY,
            reason=REASON_MONITOR_INTERFACE_NOT_RADIOTAP,
            iface=clean_iface,
            arphrd_type=None,
            detail=f"unparseable_type:{(raw_text or '').strip()!r}",
        )

    if iface_type != ARPHRD_IEEE80211_RADIOTAP:
        return MonitorInterfaceStatus(
            available=False,
            status=STATUS_STANDBY,
            reason=REASON_MONITOR_INTERFACE_NOT_RADIOTAP,
            iface=clean_iface,
            arphrd_type=iface_type,
            detail=f"expected_{ARPHRD_IEEE80211_RADIOTAP}_got_{iface_type}",
        )

    return MonitorInterfaceStatus(
        available=True,
        status=STATUS_LIVE,
        reason=REASON_OK,
        iface=clean_iface,
        arphrd_type=iface_type,
        detail="radiotap_monitor_ready",
    )


# ---------------------------------------------------------------------------
# Offline Radiotap PCAP Reader (Non-Mocked Binary Parsing)
# ---------------------------------------------------------------------------


class PcapFormatError(ValueError):
    """Raised when an offline PCAP capture is malformed, unsafe, or non-radiotap."""

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        super().__init__(message)


def iter_pcap_packets(
    pcap_path: Union[str, os.PathLike[str]],
    *,
    max_file_bytes: int = MAX_PCAP_FILE_BYTES,
) -> Iterator[Tuple[float, bytes]]:
    """Yield ``(timestamp_epoch_s, raw_packet_bytes)`` from a libpcap radiotap file.

    Supports little-endian and big-endian libpcap files in both microsecond
    (``0xA1B2C3D4``) and nanosecond (``0xA1B23C4D``) timestamp formats. Refuses
    symlinks, non-regular files, oversized files, and non-``DLT_IEEE802_11_RADIO``
    (127) link types.
    """
    path_str = os.fspath(pcap_path)
    try:
        pre_st = os.lstat(path_str)
    except OSError as exc:
        raise PcapFormatError(REASON_PCAP_INVALID, f"Cannot stat PCAP {path_str}: {exc}") from exc

    if stat.S_ISLNK(pre_st.st_mode):
        raise PcapFormatError(
            REASON_PCAP_UNSAFE_SYMLINK,
            f"Refusing symlinked PCAP file: {path_str}",
        )
    if not stat.S_ISREG(pre_st.st_mode):
        raise PcapFormatError(
            REASON_PCAP_INVALID,
            f"Refusing non-regular PCAP path: {path_str}",
        )
    if pre_st.st_size > max_file_bytes:
        raise PcapFormatError(
            REASON_PCAP_INVALID,
            f"PCAP file exceeds max size ({pre_st.st_size} > {max_file_bytes}): {path_str}",
        )

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path_str, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PcapFormatError(
                REASON_PCAP_UNSAFE_SYMLINK,
                f"Refusing symlinked PCAP file: {path_str}",
            ) from exc
        raise PcapFormatError(REASON_PCAP_INVALID, f"Cannot open PCAP {path_str}: {exc}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PcapFormatError(REASON_PCAP_INVALID, f"Not a regular PCAP file: {path_str}")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            ghdr = fh.read(24)
            if len(ghdr) < 24:
                raise PcapFormatError(
                    REASON_PCAP_INVALID,
                    f"Truncated PCAP global header ({len(ghdr)} bytes): {path_str}",
                )
            (magic_le,) = struct.unpack_from("<I", ghdr, 0)
            if magic_le == _PCAP_MAGIC_USEC_LE:
                endian, subsec_div = "<", 1_000_000.0
            elif magic_le == _PCAP_MAGIC_USEC_BE:
                endian, subsec_div = ">", 1_000_000.0
            elif magic_le == _PCAP_MAGIC_NSEC_LE:
                endian, subsec_div = "<", 1_000_000_000.0
            elif magic_le == _PCAP_MAGIC_NSEC_BE:
                endian, subsec_div = ">", 1_000_000_000.0
            else:
                raise PcapFormatError(
                    REASON_PCAP_INVALID,
                    f"Unrecognized PCAP magic 0x{magic_le:08x}: {path_str}",
                )

            _v_maj, _v_min, _tz, _sigfigs, _snaplen, network = struct.unpack_from(
                f"{endian}HHiiii", ghdr, 4
            )
            linktype = network & 0x0FFFFFFF
            if linktype != DLT_IEEE802_11_RADIO:
                raise PcapFormatError(
                    REASON_PCAP_NOT_RADIOTAP,
                    f"Expected DLT_IEEE802_11_RADIO ({DLT_IEEE802_11_RADIO}), got {linktype}",
                )

            rec_struct = struct.Struct(f"{endian}IIII")
            while True:
                rec_hdr = fh.read(16)
                if not rec_hdr:
                    break
                if len(rec_hdr) < 16:
                    break
                ts_sec, ts_sub, incl_len, _orig_len = rec_struct.unpack(rec_hdr)
                if incl_len > MAX_PCAP_PACKET_BYTES:
                    raise PcapFormatError(
                        REASON_PCAP_INVALID,
                        f"PCAP packet length {incl_len} exceeds {MAX_PCAP_PACKET_BYTES}",
                    )
                pkt = fh.read(incl_len)
                if len(pkt) < incl_len:
                    break
                yield float(ts_sec) + (float(ts_sub) / subsec_div), pkt
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


class PcapPacketSource:
    """Packet source adapter reading radiotap frames sequentially from a ``.pcap`` file."""

    def __init__(
        self,
        pcap_path: Union[str, os.PathLike[str]],
        *,
        max_file_bytes: int = MAX_PCAP_FILE_BYTES,
    ) -> None:
        self.pcap_path = os.fspath(pcap_path)
        self.max_file_bytes = int(max_file_bytes)
        self._packets: List[Tuple[float, bytes]] = []
        self._idx = 0
        self._opened = False

    def open(self) -> None:
        self._packets = list(
            iter_pcap_packets(self.pcap_path, max_file_bytes=self.max_file_bytes)
        )
        self._idx = 0
        self._opened = True

    def recv(self, timeout_s: float = 0.0) -> Optional[Tuple[float, bytes]]:
        del timeout_s
        if not self._opened or self._idx >= len(self._packets):
            return None
        item = self._packets[self._idx]
        self._idx += 1
        return item

    @property
    def exhausted(self) -> bool:
        return self._opened and self._idx >= len(self._packets)

    def close(self) -> None:
        self._opened = False


# ---------------------------------------------------------------------------
# High-Rate Per-Transmitter Sliding Window & Feature Extraction (10-50 Hz)
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class TxSample:
    """Single accepted radiotap observation for a transmitter."""

    ts: float
    signal_dbm: float
    noise_dbm: Optional[float]
    freq_mhz: Optional[int]
    rate_mbps: Optional[float]
    antenna: Optional[int]
    frame_type: int


@dataclasses.dataclass
class TransmitterBaseline:
    """Stationary per-transmitter RF baseline with convergence tracking."""

    tx_mac: str
    mean_dbm: float
    var_dbm2: float
    doppler_proxy_db_per_s: float
    fading_energy_dbm2: float
    freq_mhz: Optional[int]
    sample_count: int
    converged: bool
    drift_ratio: float
    updated_ts: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tx_mac": self.tx_mac,
            "mean_dbm": round(self.mean_dbm, 4),
            "var_dbm2": round(self.var_dbm2, 4),
            "doppler_proxy_db_per_s": round(self.doppler_proxy_db_per_s, 4),
            "fading_energy_dbm2": round(self.fading_energy_dbm2, 4),
            "freq_mhz": self.freq_mhz,
            "sample_count": self.sample_count,
            "converged": self.converged,
            "drift_ratio": round(self.drift_ratio, 4),
            "updated_ts": self.updated_ts,
        }


@dataclasses.dataclass(frozen=True)
class TransmitterFeatures:
    """Live sliding-window multipath fading and Doppler-proxy feature vector."""

    tx_mac: str
    sample_count: int
    sample_rate_hz: float
    freq_mhz: Optional[int]
    band: Optional[str]
    rate_mbps: Optional[float]
    antenna: Optional[int]
    rssi_mean_dbm: float
    rssi_var_dbm2: float
    short_var_dbm2: float
    fading_energy_dbm2: float
    doppler_proxy_db_per_s: float
    baseline_converged: bool
    perturbation_score: float
    last_ts: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tx_mac": self.tx_mac,
            "sample_count": self.sample_count,
            "sample_rate_hz": round(self.sample_rate_hz, 3),
            "freq_mhz": self.freq_mhz,
            "band": self.band,
            "rate_mbps": self.rate_mbps,
            "antenna": self.antenna,
            "rssi_mean_dbm": round(self.rssi_mean_dbm, 3),
            "rssi_var_dbm2": round(self.rssi_var_dbm2, 4),
            "short_var_dbm2": round(self.short_var_dbm2, 4),
            "fading_energy_dbm2": round(self.fading_energy_dbm2, 4),
            "doppler_proxy_db_per_s": round(self.doppler_proxy_db_per_s, 4),
            "baseline_converged": self.baseline_converged,
            "perturbation_score": round(self.perturbation_score, 4),
            "last_ts": self.last_ts,
        }


class TransmitterWindowTracker:
    """Maintains high-rate (10-50 Hz) per-transmitter sliding windows and baselines."""

    def __init__(
        self,
        *,
        target_hz: float = DEFAULT_TARGET_HZ,
        window_s: float = DEFAULT_WINDOW_S,
        short_window_s: float = DEFAULT_SHORT_WINDOW_S,
        min_samples: int = DEFAULT_MIN_SAMPLES,
        baseline_min_samples: int = DEFAULT_BASELINE_MIN_SAMPLES,
        convergence_drift_max: float = DEFAULT_BASELINE_CONVERGENCE_DRIFT,
        max_tx_age_s: float = DEFAULT_MAX_TX_AGE_S,
        max_transmitters: int = DEFAULT_MAX_TRANSMITTERS,
        max_samples_per_tx: int = DEFAULT_MAX_SAMPLES_PER_TX,
        mgmt_and_data_only: bool = True,
    ) -> None:
        self.target_hz = require_bounded_float(
            target_hz, "target_hz", min_value=MIN_TARGET_HZ, max_value=MAX_TARGET_HZ
        )
        self.window_s = require_positive_float(window_s, "window_s")
        self.short_window_s = require_positive_float(short_window_s, "short_window_s")
        self.min_samples = require_int(min_samples, "min_samples", min_value=2)
        self.baseline_min_samples = require_int(
            baseline_min_samples, "baseline_min_samples", min_value=4
        )
        self.convergence_drift_max = require_positive_float(
            convergence_drift_max, "convergence_drift_max"
        )
        self.max_tx_age_s = require_positive_float(max_tx_age_s, "max_tx_age_s")
        self.max_transmitters = require_int(max_transmitters, "max_transmitters", min_value=1)
        self.max_samples_per_tx = require_int(
            max_samples_per_tx, "max_samples_per_tx", min_value=8
        )
        self.mgmt_and_data_only = bool(mgmt_and_data_only)

        self._windows: Dict[str, Deque[TxSample]] = {}
        self._calibration_bufs: Dict[str, List[TxSample]] = {}
        self._baselines: Dict[str, TransmitterBaseline] = {}
        self.frames_ingested = 0
        self.frames_dropped_filter = 0

    @property
    def baselines(self) -> Dict[str, TransmitterBaseline]:
        return dict(self._baselines)

    def load_baselines(self, baselines: Mapping[str, Mapping[str, Any]]) -> None:
        """Load previously persisted stationary baselines."""
        for tx_mac, raw in baselines.items():
            if not isinstance(raw, Mapping):
                continue
            mean_dbm = _coerce_float(raw.get("mean_dbm"))
            var_dbm2 = _coerce_float(raw.get("var_dbm2"))
            doppler = _coerce_float(raw.get("doppler_proxy_db_per_s"))
            fading = _coerce_float(raw.get("fading_energy_dbm2"))
            if mean_dbm is None or var_dbm2 is None or doppler is None or fading is None:
                continue
            freq = raw.get("freq_mhz")
            freq_int = int(freq) if isinstance(freq, int) and not isinstance(freq, bool) else None
            sc = raw.get("sample_count", self.baseline_min_samples)
            sc_int = int(sc) if isinstance(sc, int) and not isinstance(sc, bool) else self.baseline_min_samples
            drift = _coerce_float(raw.get("drift_ratio")) or 0.0
            updated = _coerce_float(raw.get("updated_ts")) or 0.0
            self._baselines[str(tx_mac).lower()] = TransmitterBaseline(
                tx_mac=str(tx_mac).lower(),
                mean_dbm=mean_dbm,
                var_dbm2=max(0.0, var_dbm2),
                doppler_proxy_db_per_s=max(0.0, doppler),
                fading_energy_dbm2=max(0.0, fading),
                freq_mhz=freq_int,
                sample_count=sc_int,
                converged=bool(raw.get("converged", True)),
                drift_ratio=max(0.0, drift),
                updated_ts=updated,
            )

    def ingest_frame(
        self,
        frame: RadiotapFrame,
        *,
        calibrate: bool = False,
    ) -> Optional[str]:
        """Ingest one parsed ``RadiotapFrame`` into the per-transmitter window.

        Returns the transmitter MAC key if accepted, or ``None`` if filtered.
        """
        if frame.flags is not None and (frame.flags & RADIOTAP_FLAG_BADFCS):
            self.frames_dropped_filter += 1
            return None
        if self.mgmt_and_data_only and frame.frame_type not in (0, 2):
            self.frames_dropped_filter += 1
            return None
        if frame.signal_dbm is None or not math.isfinite(float(frame.ts)):
            self.frames_dropped_filter += 1
            return None
        tx_mac = (frame.ta or frame.bssid or "").strip().lower()
        if not tx_mac:
            self.frames_dropped_filter += 1
            return None

        sample = TxSample(
            ts=float(frame.ts),
            signal_dbm=float(frame.signal_dbm),
            noise_dbm=float(frame.noise_dbm) if frame.noise_dbm is not None else None,
            freq_mhz=frame.freq_mhz,
            rate_mbps=frame.rate_mbps,
            antenna=frame.antenna,
            frame_type=int(frame.frame_type) if frame.frame_type is not None else -1,
        )

        if tx_mac not in self._windows and len(self._windows) >= self.max_transmitters:
            # Evict the stalest transmitter to bound memory
            oldest_mac = min(
                self._windows.keys(),
                key=lambda k: self._windows[k][-1].ts if self._windows[k] else -math.inf,
            )
            self._windows.pop(oldest_mac, None)
            self._calibration_bufs.pop(oldest_mac, None)

        dq = self._windows.get(tx_mac)
        if dq is None:
            dq = collections.deque(maxlen=self.max_samples_per_tx)
            self._windows[tx_mac] = dq

        # Drop severely out-of-order frames older than the sliding window
        if dq and sample.ts < dq[-1].ts - self.window_s:
            self.frames_dropped_filter += 1
            return None

        dq.append(sample)
        cutoff = sample.ts - self.window_s
        while len(dq) > 1 and dq[0].ts < cutoff:
            dq.popleft()

        self.frames_ingested += 1

        if calibrate or tx_mac not in self._baselines or not self._baselines[tx_mac].converged:
            cal_buf = self._calibration_bufs.setdefault(tx_mac, [])
            cal_buf.append(sample)
            if len(cal_buf) > self.max_samples_per_tx:
                del cal_buf[: len(cal_buf) - self.max_samples_per_tx]
            self._update_baseline(tx_mac, cal_buf)

        return tx_mac

    def _compute_dynamics(self, samples: Sequence[TxSample]) -> Tuple[float, float, float]:
        """Return ``(sample_rate_hz, fading_energy_dbm2, doppler_proxy_db_per_s)``."""
        n = len(samples)
        if n < 2:
            return 0.0, 0.0, 0.0

        dt_total = max(0.0, samples[-1].ts - samples[0].ts)
        dt_floor = 1.0 / max(self.target_hz * 4.0, 100.0)
        sample_rate_hz = (n - 1) / dt_total if dt_total >= dt_floor else float(n)

        sq_diffs: List[float] = []
        sq_slews: List[float] = []
        for i in range(1, n):
            dr = samples[i].signal_dbm - samples[i - 1].signal_dbm
            dt_i = max(samples[i].ts - samples[i - 1].ts, dt_floor)
            sq_diffs.append(dr * dr)
            slew = dr / dt_i
            sq_slews.append(slew * slew)

        fading_energy = sum(sq_diffs) / len(sq_diffs)
        doppler_proxy = math.sqrt(sum(sq_slews) / len(sq_slews))
        return sample_rate_hz, fading_energy, doppler_proxy

    def _update_baseline(self, tx_mac: str, cal_buf: Sequence[TxSample]) -> None:
        n = len(cal_buf)
        if n < 2:
            return
        rssis = [s.signal_dbm for s in cal_buf]
        mean_dbm, var_dbm2 = _sample_mean_var(rssis)
        _, fading_energy, doppler_proxy = self._compute_dynamics(cal_buf)

        # Split-half stability check for stationary baseline convergence
        converged = False
        drift_ratio = 1.0
        if n >= self.baseline_min_samples:
            mid = n // 2
            m1, v1 = _sample_mean_var(rssis[:mid])
            m2, v2 = _sample_mean_var(rssis[mid:])
            mean_drift = abs(m2 - m1) / max(math.sqrt(var_dbm2), DEFAULT_STD_FLOOR_DBM)
            var_drift = abs(v2 - v1) / max(var_dbm2, DEFAULT_VAR_FLOOR_DBM2)
            drift_ratio = max(mean_drift, var_drift)
            converged = drift_ratio <= self.convergence_drift_max

        freq_mhz = next((s.freq_mhz for s in reversed(cal_buf) if s.freq_mhz is not None), None)
        self._baselines[tx_mac] = TransmitterBaseline(
            tx_mac=tx_mac,
            mean_dbm=mean_dbm,
            var_dbm2=var_dbm2,
            doppler_proxy_db_per_s=doppler_proxy,
            fading_energy_dbm2=fading_energy,
            freq_mhz=freq_mhz,
            sample_count=n,
            converged=converged,
            drift_ratio=drift_ratio,
            updated_ts=cal_buf[-1].ts,
        )

    def extract_features(self, now: Optional[float] = None) -> Dict[str, TransmitterFeatures]:
        """Extract current per-transmitter multipath fading and Doppler-proxy features."""
        if now is None:
            ref_now = max(
                (dq[-1].ts for dq in self._windows.values() if dq),
                default=time.time(),
            )
        else:
            ref_now = float(now)

        out: Dict[str, TransmitterFeatures] = {}
        stale_cutoff = ref_now - self.max_tx_age_s
        win_cutoff = ref_now - self.window_s
        short_cutoff = ref_now - self.short_window_s

        for tx_mac, dq in list(self._windows.items()):
            if not dq or dq[-1].ts < stale_cutoff:
                continue
            active = [s for s in dq if s.ts >= win_cutoff]
            if not active:
                continue

            rssis = [s.signal_dbm for s in active]
            mean_dbm, var_dbm2 = _sample_mean_var(rssis)

            short_rssis = [s.signal_dbm for s in active if s.ts >= short_cutoff]
            _, short_var_dbm2 = _sample_mean_var(short_rssis) if len(short_rssis) >= 2 else (mean_dbm, 0.0)

            sample_rate_hz, fading_energy, doppler_proxy = self._compute_dynamics(active)
            last_sample = active[-1]
            freq_mhz = next((s.freq_mhz for s in reversed(active) if s.freq_mhz is not None), None)
            rate_mbps = next((s.rate_mbps for s in reversed(active) if s.rate_mbps is not None), None)
            antenna = next((s.antenna for s in reversed(active) if s.antenna is not None), None)

            base = self._baselines.get(tx_mac)
            perturbation_score = 0.0
            baseline_converged = False
            if base is not None and base.converged and len(active) >= self.min_samples:
                baseline_converged = True
                var_excess = max(
                    0.0,
                    (var_dbm2 - base.var_dbm2) / max(base.var_dbm2, DEFAULT_VAR_FLOOR_DBM2),
                )
                mean_shift = abs(mean_dbm - base.mean_dbm) / max(
                    math.sqrt(base.var_dbm2), DEFAULT_STD_FLOOR_DBM
                )
                doppler_excess = max(
                    0.0,
                    (doppler_proxy - base.doppler_proxy_db_per_s)
                    / max(base.doppler_proxy_db_per_s, DEFAULT_DOPPLER_FLOOR_DB_PER_S),
                )
                fading_excess = max(
                    0.0,
                    (fading_energy - base.fading_energy_dbm2)
                    / max(base.fading_energy_dbm2, DEFAULT_FADING_FLOOR_DBM2),
                )
                # Weighted combination of multipath fading, mean attenuation, and Doppler proxy
                raw_score = (
                    0.35 * var_excess
                    + 0.25 * mean_shift
                    + 0.25 * doppler_excess
                    + 0.15 * fading_excess
                )
                perturbation_score = raw_score * _band_weight(freq_mhz)

            out[tx_mac] = TransmitterFeatures(
                tx_mac=tx_mac,
                sample_count=len(active),
                sample_rate_hz=sample_rate_hz,
                freq_mhz=freq_mhz,
                band=classify_band(freq_mhz),
                rate_mbps=rate_mbps,
                antenna=antenna,
                rssi_mean_dbm=mean_dbm,
                rssi_var_dbm2=var_dbm2,
                short_var_dbm2=short_var_dbm2,
                fading_energy_dbm2=fading_energy,
                doppler_proxy_db_per_s=doppler_proxy,
                baseline_converged=baseline_converged,
                perturbation_score=perturbation_score,
                last_ts=last_sample.ts,
            )

        return out

    def baseline_summary(self) -> Dict[str, Any]:
        total = len(self._baselines)
        converged = sum(1 for b in self._baselines.values() if b.converged)
        return {
            "transmitter_count": total,
            "converged_count": converged,
            "converged": total > 0 and converged == total,
            "transmitters": {k: v.to_dict() for k, v in sorted(self._baselines.items())},
        }


# ---------------------------------------------------------------------------
# Multi-Radio Read-Only Fusion Adapters (IMU, LTE 0xB112 Dual-Antenna, RTL-SDR)
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class ImuAnchor:
    """IMU gravity/heading frame anchor from ``sensor_probe``."""

    status: str
    reason: str
    anchored: bool
    stationary: Optional[bool]
    pitch_deg: float
    roll_deg: float
    heading_deg: float
    gravity_mps2: Optional[float]
    tilt_delta_deg: Optional[float]
    rotation_body_to_world: Tuple[
        Tuple[float, float, float],
        Tuple[float, float, float],
        Tuple[float, float, float],
    ]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "adapter": "sensor_probe",
            "status": self.status,
            "reason": self.reason,
            "anchored": self.anchored,
            "stationary": self.stationary,
            "pitch_deg": round(self.pitch_deg, 3) if self.anchored else None,
            "roll_deg": round(self.roll_deg, 3) if self.anchored else None,
            "heading_deg": round(self.heading_deg, 3) if self.anchored else None,
            "gravity_mps2": round(self.gravity_mps2, 4) if self.gravity_mps2 is not None else None,
            "tilt_delta_deg": (
                round(self.tilt_delta_deg, 3) if self.tilt_delta_deg is not None else None
            ),
        }


def read_imu_anchor(
    state_file: Optional[str] = DEFAULT_SENSOR_STATE_FILE,
    jsonl_file: Optional[str] = DEFAULT_SENSOR_JSONL_FILE,
    *,
    baseline_orientation: Optional[Mapping[str, Any]] = None,
    now: Optional[float] = None,
    max_age_s: float = DEFAULT_ADAPTER_MAX_AGE_S,
    max_tilt_delta_deg: float = DEFAULT_MAX_TILT_DELTA_DEG,
) -> ImuAnchor:
    """Read IMU gravity/heading anchor from ``sensor_probe``."""
    raw = read_sensor_orientation_adapter(
        state_file=state_file,
        jsonl_file=jsonl_file,
        baseline_orientation=baseline_orientation,
        now=now,
        max_age_s=max_age_s,
        max_tilt_delta_deg=max_tilt_delta_deg,
    )
    if raw.get("status") != STATUS_LIVE or not isinstance(raw.get("orientation"), Mapping):
        return ImuAnchor(
            status=STATUS_STANDBY,
            reason=str(raw.get("reason") or "SENSOR_PROBE_STANDBY"),
            anchored=False,
            stationary=None,
            pitch_deg=0.0,
            roll_deg=0.0,
            heading_deg=0.0,
            gravity_mps2=None,
            tilt_delta_deg=None,
            rotation_body_to_world=_rotation_matrix_body_to_world(0.0, 0.0, 0.0),
        )

    orient = raw["orientation"]
    pitch = _coerce_float(orient.get("pitch_deg")) or 0.0
    roll = _coerce_float(orient.get("roll_deg")) or 0.0
    heading = _coerce_float(orient.get("heading_deg")) or 0.0
    gravity = _coerce_float(orient.get("gravity_mps2"))
    tilt_delta = _coerce_float(raw.get("tilt_delta_deg"))
    stationary = raw.get("stationary")
    if not isinstance(stationary, bool):
        stationary = None

    return ImuAnchor(
        status=STATUS_LIVE,
        reason=str(raw.get("reason") or REASON_OK),
        anchored=True,
        stationary=stationary,
        pitch_deg=pitch,
        roll_deg=roll,
        heading_deg=heading,
        gravity_mps2=gravity,
        tilt_delta_deg=tilt_delta,
        rotation_body_to_world=_rotation_matrix_body_to_world(roll, pitch, heading),
    )


def read_lte_dual_antenna_adapter(
    lte_dir: Optional[str] = DEFAULT_LTE_DIR,
    state_file: Optional[str] = DEFAULT_LTE_STATE_FILE,
    *,
    now: Optional[float] = None,
    max_age_s: float = DEFAULT_ADAPTER_MAX_AGE_S,
    var_threshold: float = DEFAULT_LTE_VAR_THRESHOLD,
    diff_threshold_db: float = DEFAULT_LTE_DIFF_THRESHOLD_DB,
) -> Dict[str, Any]:
    """Read-only adapter for ``lte_phy_tap`` ``0xB112`` dual-antenna RSSI logs.

    Consumes both certified ``rssi_ant0_dbm`` and optional
    ``rssi_ant1_uncertified_dbm`` samples to compute per-antenna variance and
    cross-antenna differential variance (spatial diversity perturbation).
    """
    valid_max_age = require_positive_float(max_age_s, "max_age_s")
    ref_now = time.time() if now is None else float(now)
    cutoff = ref_now - max(1.0, valid_max_age)

    def _standby(reason: str, ant0_n: int = 0, ant1_n: int = 0) -> Dict[str, Any]:
        return {
            "adapter": "lte_phy_0xb112_dual_ant",
            "status": STATUS_STANDBY,
            "reason": reason,
            "ant0_sample_count": ant0_n,
            "ant1_sample_count": ant1_n,
            "ant0_mean_dbm": None,
            "ant0_var_dbm2": None,
            "ant1_mean_dbm": None,
            "ant1_var_dbm2": None,
            "dual_ant_diff_std_db": None,
            "perturbed": False,
            "log_odds_boost": 0.0,
        }

    state_obj = load_json_opt(state_file) if state_file else None
    if state_obj is not None:
        state_status = str(state_obj.get("status") or "").strip().upper()
        if state_status != STATUS_LIVE:
            reason = str(state_obj.get("reason") or state_status or "LTE_PHY_TAP_STANDBY").strip()
            return _standby(reason)
        state_ts = parse_ts_epoch(state_obj, keys=("ts", "ts_epoch"))
        if state_ts is not None and state_ts < cutoff:
            return _standby("LTE_PHY_TAP_STATE_STALE")

    if not lte_dir or not os.path.isdir(lte_dir):
        return _standby("LTE_PHY_TAP_ABSENT")

    try:
        jsonl_files = sorted(
            os.path.join(lte_dir, f)
            for f in os.listdir(lte_dir)
            if f.endswith(".jsonl")
        )
    except OSError:
        jsonl_files = []

    if not jsonl_files:
        return _standby("LTE_PHY_TAP_NO_LOGS")

    ant0_vals: List[float] = []
    ant1_vals: List[float] = []
    diff_vals: List[float] = []

    for path in jsonl_files[-2:]:
        for rec in load_jsonl(path, skip_invalid=True):
            if rec.get("type") != "phy_0xb112" and rec.get("log_code") != "0xB112":
                continue
            ts = parse_ts_epoch(rec, keys=("rx_ts", "ts_epoch", "ts"))
            if ts is None or ts < cutoff:
                continue
            r0 = _coerce_float(rec.get("rssi_ant0_dbm"))
            r1 = _coerce_float(rec.get("rssi_ant1_uncertified_dbm"))
            if r1 is None:
                r1 = _coerce_float(rec.get("rssi_ant1_dbm"))
            valid_r0 = r0 is not None and -140.0 <= r0 <= -20.0
            valid_r1 = r1 is not None and -140.0 <= r1 <= -20.0
            if valid_r0:
                ant0_vals.append(r0)  # type: ignore[arg-type]
            if valid_r1:
                ant1_vals.append(r1)  # type: ignore[arg-type]
            if valid_r0 and valid_r1:
                diff_vals.append(r0 - r1)  # type: ignore[operator]

    if len(ant0_vals) < 2 and len(ant1_vals) < 2:
        return _standby("LTE_PHY_TAP_STALE_OR_INSUFFICIENT", len(ant0_vals), len(ant1_vals))

    ant0_mean, ant0_var = _sample_mean_var(ant0_vals) if len(ant0_vals) >= 2 else (None, None)
    ant1_mean, ant1_var = _sample_mean_var(ant1_vals) if len(ant1_vals) >= 2 else (None, None)
    diff_std: Optional[float] = None
    if len(diff_vals) >= 2:
        _, diff_var = _sample_mean_var(diff_vals)
        diff_std = math.sqrt(diff_var)

    max_var = max(v for v in (ant0_var, ant1_var) if v is not None)
    var_perturbed = max_var >= float(var_threshold)
    diff_perturbed = diff_std is not None and diff_std >= float(diff_threshold_db)
    perturbed = var_perturbed or diff_perturbed

    boost = 0.0
    if var_perturbed:
        boost += min(0.60, 0.20 + 0.15 * (max_var / max(0.5, float(var_threshold))))
    if diff_perturbed and diff_std is not None:
        boost += min(0.45, 0.15 + 0.10 * (diff_std / max(0.5, float(diff_threshold_db))))
    boost = min(0.85, boost)

    return {
        "adapter": "lte_phy_0xb112_dual_ant",
        "status": STATUS_LIVE,
        "reason": REASON_OK,
        "ant0_sample_count": len(ant0_vals),
        "ant1_sample_count": len(ant1_vals),
        "ant0_mean_dbm": round(ant0_mean, 3) if ant0_mean is not None else None,
        "ant0_var_dbm2": round(ant0_var, 4) if ant0_var is not None else None,
        "ant1_mean_dbm": round(ant1_mean, 3) if ant1_mean is not None else None,
        "ant1_var_dbm2": round(ant1_var, 4) if ant1_var is not None else None,
        "dual_ant_diff_std_db": round(diff_std, 4) if diff_std is not None else None,
        "perturbed": perturbed,
        "log_odds_boost": round(boost, 4),
    }


def read_rtl_ambient_adapter(
    rtl_dir: Optional[str] = DEFAULT_RTL_DIR,
    *,
    now: Optional[float] = None,
    max_age_s: float = DEFAULT_ADAPTER_MAX_AGE_S,
    var_threshold: float = DEFAULT_RTL_VAR_THRESHOLD,
) -> Dict[str, Any]:
    """Read-only adapter for ``rtl_sdr`` ambient RF power bins."""
    raw = read_rtl_sdr_adapter(
        rtl_dir=rtl_dir,
        now=now,
        max_age_s=max_age_s,
        var_threshold=var_threshold,
    )
    perturbed = bool(raw.get("perturbed", False))
    rssi_var = _coerce_float(raw.get("rssi_var"))
    boost = 0.0
    if raw.get("status") == STATUS_LIVE and perturbed and rssi_var is not None:
        boost = min(0.55, 0.15 + 0.12 * (rssi_var / max(0.5, float(var_threshold))))
    return {
        "adapter": "rtl_sdr_ambient_bins",
        "status": str(raw.get("status") or STATUS_STANDBY),
        "reason": str(raw.get("reason") or "RTL_SDR_STANDBY"),
        "sample_count": int(raw.get("sample_count") or 0),
        "bin_count": int(raw.get("transmitter_count") or 0),
        "eligible_bin_count": int(raw.get("eligible_transmitter_count") or 0),
        "rssi_var": rssi_var,
        "perturbed": perturbed,
        "log_odds_boost": round(boost, 4),
    }


# ---------------------------------------------------------------------------
# 3D Room Voxel Grid & Ellipsoidal Fresnel Tomography Engine
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class VoxelGridConfig:
    """Configuration for the 3D room occupancy voxel grid."""

    size_x_m: float = DEFAULT_ROOM_X_M
    size_y_m: float = DEFAULT_ROOM_Y_M
    size_z_m: float = DEFAULT_ROOM_Z_M
    nx: int = DEFAULT_GRID_NX
    ny: int = DEFAULT_GRID_NY
    nz: int = DEFAULT_GRID_NZ
    tablet_x_m: Optional[float] = None
    tablet_y_m: Optional[float] = None
    tablet_z_m: Optional[float] = None
    prior_occupancy: float = DEFAULT_PRIOR_OCCUPANCY
    occupancy_threshold: float = DEFAULT_OCCUPANCY_THRESHOLD
    ewma_alpha: float = DEFAULT_VOXEL_EWMA_ALPHA
    tx_positions: Optional[Mapping[str, Tuple[float, float, float]]] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "size_x_m", require_positive_float(self.size_x_m, "size_x_m"))
        object.__setattr__(self, "size_y_m", require_positive_float(self.size_y_m, "size_y_m"))
        object.__setattr__(self, "size_z_m", require_positive_float(self.size_z_m, "size_z_m"))
        object.__setattr__(
            self, "nx", require_int(self.nx, "nx", min_value=1, max_value=MAX_GRID_AXIS)
        )
        object.__setattr__(
            self, "ny", require_int(self.ny, "ny", min_value=1, max_value=MAX_GRID_AXIS)
        )
        object.__setattr__(
            self, "nz", require_int(self.nz, "nz", min_value=1, max_value=MAX_GRID_AXIS)
        )
        tx = self.size_x_m / 2.0 if self.tablet_x_m is None else require_bounded_float(
            self.tablet_x_m, "tablet_x_m", min_value=0.0, max_value=self.size_x_m
        )
        ty = self.size_y_m / 2.0 if self.tablet_y_m is None else require_bounded_float(
            self.tablet_y_m, "tablet_y_m", min_value=0.0, max_value=self.size_y_m
        )
        tz = min(1.0, self.size_z_m / 2.0) if self.tablet_z_m is None else require_bounded_float(
            self.tablet_z_m, "tablet_z_m", min_value=0.0, max_value=self.size_z_m
        )
        object.__setattr__(self, "tablet_x_m", tx)
        object.__setattr__(self, "tablet_y_m", ty)
        object.__setattr__(self, "tablet_z_m", tz)
        object.__setattr__(
            self,
            "prior_occupancy",
            require_bounded_float(
                self.prior_occupancy, "prior_occupancy", min_value=0.001, max_value=0.49
            ),
        )
        object.__setattr__(
            self,
            "occupancy_threshold",
            require_bounded_float(
                self.occupancy_threshold, "occupancy_threshold", min_value=0.1, max_value=0.99
            ),
        )
        object.__setattr__(
            self,
            "ewma_alpha",
            require_bounded_float(self.ewma_alpha, "ewma_alpha", min_value=0.05, max_value=1.0),
        )

    @property
    def tablet_pos(self) -> Tuple[float, float, float]:
        return (
            float(self.tablet_x_m),  # type: ignore[arg-type]
            float(self.tablet_y_m),  # type: ignore[arg-type]
            float(self.tablet_z_m),  # type: ignore[arg-type]
        )

    @property
    def voxel_size_m(self) -> Tuple[float, float, float]:
        return (
            self.size_x_m / self.nx,
            self.size_y_m / self.ny,
            self.size_z_m / self.nz,
        )

    def voxel_center(self, ix: int, iy: int, iz: int) -> Tuple[float, float, float]:
        dx, dy, dz = self.voxel_size_m
        return ((ix + 0.5) * dx, (iy + 0.5) * dy, (iz + 0.5) * dz)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "size_m": [self.size_x_m, self.size_y_m, self.size_z_m],
            "shape": [self.nx, self.ny, self.nz],
            "voxel_size_m": [round(v, 4) for v in self.voxel_size_m],
            "tablet_pos_m": [round(v, 4) for v in self.tablet_pos],
            "prior_occupancy": self.prior_occupancy,
            "occupancy_threshold": self.occupancy_threshold,
        }


class RfTomography3DEngine:
    """Reconstructs a 3D occupancy voxel grid from radiotap + multi-radio evidence."""

    def __init__(
        self,
        grid_config: Optional[VoxelGridConfig] = None,
        *,
        tracker: Optional[TransmitterWindowTracker] = None,
        perturbation_gain: float = 1.65,
    ) -> None:
        self.config = grid_config or VoxelGridConfig()
        self.tracker = tracker or TransmitterWindowTracker()
        self.perturbation_gain = require_positive_float(perturbation_gain, "perturbation_gain")

        self._tx_positions_override: Dict[str, Tuple[float, float, float]] = {}
        if self.config.tx_positions:
            for mac, pos in self.config.tx_positions.items():
                self._tx_positions_override[str(mac).lower()] = (
                    require_finite_float(pos[0], "tx_x"),
                    require_finite_float(pos[1], "tx_y"),
                    require_finite_float(pos[2], "tx_z"),
                )

        # Precompute voxel centers in flat order: idx = (ix * ny + iy) * nz + iz
        self._centers: List[Tuple[float, float, float]] = []
        self._coords: List[Tuple[int, int, int]] = []
        for ix in range(self.config.nx):
            for iy in range(self.config.ny):
                for iz in range(self.config.nz):
                    self._coords.append((ix, iy, iz))
                    self._centers.append(self.config.voxel_center(ix, iy, iz))

        self._prior_logit = _logit(self.config.prior_occupancy)
        self._probs: List[float] = [self.config.prior_occupancy] * len(self._centers)
        self.update_count = 0

    def _estimate_tx_world_pos(
        self,
        feat: TransmitterFeatures,
        imu: ImuAnchor,
    ) -> Tuple[float, float, float]:
        """Resolve 3D world-frame position for a transmitter link endpoint."""
        override = self._tx_positions_override.get(feat.tx_mac)
        if override is not None:
            # Explicit room-frame coordinates if operator mapped AP positions
            return override

        # Deterministic virtual endpoint anchored to IMU gravity/heading frame.
        # Range estimated via log-distance path loss clamped to room radius.
        tx_p = self.config.tablet_pos
        max_r = max(
            1.0,
            0.48 * min(self.config.size_x_m, self.config.size_y_m),
        )
        # Path-loss proxy: -35 dBm ~ 1.0 m, -85 dBm ~ max_r
        norm_loss = max(0.0, min(1.0, (-feat.rssi_mean_dbm - 35.0) / 50.0))
        est_range = 0.8 + norm_loss * max(0.5, max_r - 0.8)

        digest = hashlib.sha256(feat.tx_mac.encode("ascii", "ignore")).digest()
        az_rad = (int.from_bytes(digest[0:2], "big") / 65535.0) * (2.0 * math.pi)
        # Elevation biased slightly above/around tablet plane (-20 deg .. +45 deg)
        el_rad = math.radians(-20.0 + (int.from_bytes(digest[2:4], "big") / 65535.0) * 65.0)

        body_vec = (
            est_range * math.cos(el_rad) * math.cos(az_rad),
            est_range * math.cos(el_rad) * math.sin(az_rad),
            est_range * math.sin(el_rad),
        )
        world_delta = _mat3_mul_vec3(imu.rotation_body_to_world, body_vec)
        wx = max(0.0, min(self.config.size_x_m, tx_p[0] + world_delta[0]))
        wy = max(0.0, min(self.config.size_y_m, tx_p[1] + world_delta[1]))
        wz = max(0.0, min(self.config.size_z_m, tx_p[2] + world_delta[2]))
        return (wx, wy, wz)

    def _link_voxel_weights(
        self,
        tx_pos: Tuple[float, float, float],
        freq_mhz: Optional[int],
    ) -> List[float]:
        """Compute 3D ellipsoidal Fresnel-zone weights for a link ``tablet -> tx_pos``."""
        tablet_pos = self.config.tablet_pos
        link_len = _vec3_dist(tablet_pos, tx_pos)
        # Characteristic Fresnel excess-path scale combines wavelength & voxel size
        vx_diag = math.sqrt(sum(v * v for v in self.config.voxel_size_m))
        lam = _wavelength_m(freq_mhz)
        fresnel_scale = max(0.18, 0.35 * vx_diag + 1.5 * lam)

        weights: List[float] = []
        max_w = 0.0
        for center in self._centers:
            d1 = _vec3_dist(tablet_pos, center)
            d2 = _vec3_dist(center, tx_pos)
            excess = max(0.0, (d1 + d2) - link_len)
            w = math.exp(-excess / fresnel_scale)
            weights.append(w)
            if w > max_w:
                max_w = w

        if max_w > 1e-12:
            inv_max = 1.0 / max_w
            weights = [w * inv_max for w in weights]
        return weights

    def update(
        self,
        *,
        now: Optional[float] = None,
        imu_anchor: Optional[ImuAnchor] = None,
        lte_adapter: Optional[Mapping[str, Any]] = None,
        rtl_adapter: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Recompute 3D voxel occupancy probabilities from current tracker & adapters."""
        ref_now = time.time() if now is None else float(now)
        imu = imu_anchor or ImuAnchor(
            status=STATUS_STANDBY,
            reason="SENSOR_PROBE_UNCONFIGURED",
            anchored=False,
            stationary=None,
            pitch_deg=0.0,
            roll_deg=0.0,
            heading_deg=0.0,
            gravity_mps2=None,
            tilt_delta_deg=None,
            rotation_body_to_world=_rotation_matrix_body_to_world(0.0, 0.0, 0.0),
        )
        lte = dict(lte_adapter) if isinstance(lte_adapter, Mapping) else {
            "adapter": "lte_phy_0xb112_dual_ant",
            "status": STATUS_STANDBY,
            "reason": "LTE_PHY_TAP_UNCONFIGURED",
            "perturbed": False,
            "log_odds_boost": 0.0,
        }
        rtl = dict(rtl_adapter) if isinstance(rtl_adapter, Mapping) else {
            "adapter": "rtl_sdr_ambient_bins",
            "status": STATUS_STANDBY,
            "reason": "RTL_SDR_UNCONFIGURED",
            "perturbed": False,
            "log_odds_boost": 0.0,
        }

        features = self.tracker.extract_features(now=ref_now)
        converged_feats = [f for f in features.values() if f.baseline_converged]
        n_voxels = len(self._centers)

        if not features:
            return self._build_snapshot(
                ts=ref_now,
                status=STATUS_STANDBY,
                occupancy_state=OCCUPANCY_STANDBY,
                reason=REASON_NO_RADIOTAP_FRAMES,
                features=features,
                imu=imu,
                lte=lte,
                rtl=rtl,
                tx_world_positions={},
            )

        if not converged_feats:
            # Keep probabilities at prior while baselines are calibrating
            self._probs = [self.config.prior_occupancy] * n_voxels
            return self._build_snapshot(
                ts=ref_now,
                status=STATUS_LIVE,
                occupancy_state=OCCUPANCY_CALIBRATING,
                reason="BASELINE_CALIBRATING",
                features=features,
                imu=imu,
                lte=lte,
                rtl=rtl,
                tx_world_positions={},
            )

        # Dampen tomographic updates if IMU reports tablet moved/tilted
        motion_damping = 0.25 if imu.stationary is False else 1.0

        log_odds = [self._prior_logit] * n_voxels
        tx_world_positions: Dict[str, List[float]] = {}

        # 1. Wi-Fi high-rate 3D ellipsoidal Fresnel projection
        for feat in converged_feats:
            tx_pos = self._estimate_tx_world_pos(feat, imu)
            tx_world_positions[feat.tx_mac] = [round(c, 3) for c in tx_pos]
            # Deadband small baseline jitter (< 0.45) so stationary rooms stay quiet
            effective_score = max(0.0, feat.perturbation_score - 0.45)
            if effective_score <= 0.0:
                continue
            weights = self._link_voxel_weights(tx_pos, feat.freq_mhz)
            # Log-compress strong perturbations to keep Fresnel spatial contrast unsaturated
            compressed = min(3.8, math.log1p(effective_score))
            gain = self.perturbation_gain * motion_damping * compressed
            for i in range(n_voxels):
                if weights[i] > 0.02:
                    log_odds[i] += gain * weights[i]

        # 2. LTE 0xB112 dual-antenna near-field evidence (Gaussian around tablet)
        lte_boost = float(lte.get("log_odds_boost") or 0.0) if lte.get("status") == STATUS_LIVE else 0.0
        if lte_boost > 0.0:
            tablet_pos = self.config.tablet_pos
            near_radius = max(1.0, 0.35 * min(self.config.size_x_m, self.config.size_y_m))
            inv_2sigma2 = 1.0 / (2.0 * near_radius * near_radius)
            for i, center in enumerate(self._centers):
                d = _vec3_dist(tablet_pos, center)
                log_odds[i] += (lte_boost * motion_damping) * math.exp(-(d * d) * inv_2sigma2)

        # 3. RTL-SDR ambient power bin room-wide evidence
        rtl_boost = float(rtl.get("log_odds_boost") or 0.0) if rtl.get("status") == STATUS_LIVE else 0.0
        if rtl_boost > 0.0:
            adj = rtl_boost * motion_damping
            for i in range(n_voxels):
                log_odds[i] += adj

        # Convert log-odds to probabilities and apply temporal EWMA smoothing
        alpha = self.config.ewma_alpha
        for i in range(n_voxels):
            inst_p = _sigmoid(log_odds[i])
            if self.update_count == 0:
                self._probs[i] = inst_p
            else:
                self._probs[i] = (alpha * inst_p) + ((1.0 - alpha) * self._probs[i])

        self.update_count += 1

        max_prob = max(self._probs) if self._probs else 0.0
        occ_state = (
            OCCUPANCY_OCCUPIED
            if max_prob >= self.config.occupancy_threshold
            else OCCUPANCY_EMPTY
        )
        reason = "TABLET_MOVED_DAMPENED" if imu.stationary is False else REASON_OK

        return self._build_snapshot(
            ts=ref_now,
            status=STATUS_LIVE,
            occupancy_state=occ_state,
            reason=reason,
            features=features,
            imu=imu,
            lte=lte,
            rtl=rtl,
            tx_world_positions=tx_world_positions,
        )

    def _build_snapshot(
        self,
        *,
        ts: float,
        status: str,
        occupancy_state: str,
        reason: str,
        features: Mapping[str, TransmitterFeatures],
        imu: ImuAnchor,
        lte: Mapping[str, Any],
        rtl: Mapping[str, Any],
        tx_world_positions: Mapping[str, List[float]],
    ) -> Dict[str, Any]:
        nx, ny, nz = self.config.nx, self.config.ny, self.config.nz
        grid_3d: List[List[List[float]]] = []
        occupied_voxels: List[Dict[str, Any]] = []
        peak_prob = -1.0
        peak_voxel: Optional[Dict[str, Any]] = None
        w_sum = 0.0
        cx_sum = 0.0
        cy_sum = 0.0
        cz_sum = 0.0

        idx = 0
        for ix in range(nx):
            plane_x: List[List[float]] = []
            for iy in range(ny):
                col_z: List[float] = []
                for iz in range(nz):
                    p = round(self._probs[idx], 4)
                    col_z.append(p)
                    center = self._centers[idx]
                    if p > peak_prob:
                        peak_prob = p
                        peak_voxel = {
                            "indices": [ix, iy, iz],
                            "center_m": [round(c, 3) for c in center],
                            "probability": p,
                        }
                    if p >= self.config.occupancy_threshold:
                        occupied_voxels.append(
                            {
                                "indices": [ix, iy, iz],
                                "center_m": [round(c, 3) for c in center],
                                "probability": p,
                            }
                        )
                        w_sum += p
                        cx_sum += p * center[0]
                        cy_sum += p * center[1]
                        cz_sum += p * center[2]
                    idx += 1
                plane_x.append(col_z)
            grid_3d.append(plane_x)

        center_of_mass: Optional[List[float]] = None
        if w_sum > 0.0:
            center_of_mass = [
                round(cx_sum / w_sum, 3),
                round(cy_sum / w_sum, 3),
                round(cz_sum / w_sum, 3),
            ]

        mean_prob = sum(self._probs) / len(self._probs) if self._probs else 0.0
        return {
            "kind": "tomography_3d_snapshot",
            "module": MODULE_NAME,
            "ts": ts,
            "utc": utc_iso(ts),
            "status": status,
            "occupancy_state": occupancy_state,
            "reason": reason,
            "frames_ingested": self.tracker.frames_ingested,
            "frames_dropped_filter": self.tracker.frames_dropped_filter,
            "active_transmitters": len(features),
            "converged_transmitters": sum(1 for f in features.values() if f.baseline_converged),
            "grid_config": self.config.to_dict(),
            "max_occupancy_prob": round(max(0.0, peak_prob), 4),
            "mean_occupancy_prob": round(mean_prob, 4),
            "occupied_voxel_count": len(occupied_voxels),
            "peak_voxel": peak_voxel,
            "center_of_mass_m": center_of_mass,
            "occupied_voxels": occupied_voxels,
            "grid": grid_3d,
            "transmitters": {k: v.to_dict() for k, v in sorted(features.items())},
            "tx_world_positions_m": dict(sorted(tx_world_positions.items())),
            "adapters": {
                "imu": imu.to_dict(),
                "lte_0xb112": dict(lte),
                "rtl_sdr": dict(rtl),
            },
        }


# ---------------------------------------------------------------------------
# End-to-End Orchestration & Standby Degradation
# ---------------------------------------------------------------------------


def _build_standby_payload(
    *,
    iface: str,
    reason: str,
    detail: Optional[str] = None,
    monitor_status: Optional[MonitorInterfaceStatus] = None,
    grid_config: Optional[VoxelGridConfig] = None,
    source_mode: str = "monitor",
) -> Dict[str, Any]:
    now = time.time()
    cfg = grid_config or VoxelGridConfig()
    return {
        "kind": "tomography_3d_snapshot",
        "module": MODULE_NAME,
        "ts": now,
        "utc": utc_iso(now),
        "status": STATUS_STANDBY,
        "occupancy_state": OCCUPANCY_STANDBY,
        "reason": reason,
        "detail": detail,
        "source_mode": source_mode,
        "iface": iface,
        "monitor_interface": monitor_status.to_dict() if monitor_status is not None else None,
        "frames_ingested": 0,
        "frames_dropped_filter": 0,
        "active_transmitters": 0,
        "converged_transmitters": 0,
        "grid_config": cfg.to_dict(),
        "max_occupancy_prob": None,
        "mean_occupancy_prob": None,
        "occupied_voxel_count": 0,
        "peak_voxel": None,
        "center_of_mass_m": None,
        "occupied_voxels": [],
        "grid": None,
    }


def _persist_state_nonfatal(path: Optional[str], payload: Mapping[str, Any]) -> Optional[str]:
    if not path:
        return None
    try:
        write_json_atomic(path, payload)
        return None
    except OSError as exc:
        return f"{type(exc).__name__}:{exc.errno}"


def run_tomography(
    *,
    iface: str = DEFAULT_IFACE,
    pcap_path: Optional[str] = None,
    duration_s: float = DEFAULT_DURATION_S,
    calibrate_s: float = 0.0,
    target_hz: float = DEFAULT_TARGET_HZ,
    grid_config: Optional[VoxelGridConfig] = None,
    state_file: Optional[str] = DEFAULT_STATE_FILE,
    events_file: Optional[str] = DEFAULT_EVENTS_FILE,
    baseline_file: Optional[str] = DEFAULT_BASELINE_FILE,
    lockfile: Optional[str] = DEFAULT_LOCKFILE,
    sensor_state_file: Optional[str] = DEFAULT_SENSOR_STATE_FILE,
    sensor_jsonl_file: Optional[str] = DEFAULT_SENSOR_JSONL_FILE,
    lte_dir: Optional[str] = DEFAULT_LTE_DIR,
    lte_state_file: Optional[str] = DEFAULT_LTE_STATE_FILE,
    rtl_dir: Optional[str] = DEFAULT_RTL_DIR,
    sys_net_dir: Union[str, os.PathLike[str]] = DEFAULT_SYS_NET_DIR,
    packet_source: Optional[Any] = None,
    poll_timeout_s: float = DEFAULT_POLL_TIMEOUT_S,
    install_signal_handlers: bool = False,
    env: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Run the 3D RF tomography pipeline from a live monitor interface or offline PCAP.

    Requires explicit monitor-interface availability (``ARPHRD_IEEE80211_RADIOTAP``)
    when ``pcap_path`` and ``packet_source`` are not supplied; otherwise enters
    ``STANDBY`` with a structured reason.
    """
    valid_duration = require_bounded_float(
        duration_s, "duration_s", min_value=0.001, max_value=MAX_DURATION_S
    )
    valid_calibrate = require_non_negative_float(calibrate_s, "calibrate_s")
    valid_hz = require_bounded_float(
        target_hz, "target_hz", min_value=MIN_TARGET_HZ, max_value=MAX_TARGET_HZ
    )
    cfg = grid_config or VoxelGridConfig()
    source_env = os.environ if env is None else env

    def _resolve(val: Optional[str], default_val: str, filename: str) -> Optional[str]:
        if not val:
            return None
        if os.fspath(val) == default_val:
            return str(lab_runtime_path(MODULE_NAME, filename, env=source_env))
        return os.fspath(val)

    resolved_state = _resolve(state_file, DEFAULT_STATE_FILE, "tomography_state.json")
    resolved_events = _resolve(events_file, DEFAULT_EVENTS_FILE, "tomography_events.jsonl")
    resolved_baseline = _resolve(baseline_file, DEFAULT_BASELINE_FILE, "tomography_baseline.json")
    resolved_lock = _resolve(lockfile, DEFAULT_LOCKFILE, "rf_tomography_3d.lock")

    lock: Optional[LabInstanceLock] = LabInstanceLock(resolved_lock) if resolved_lock else None
    if lock is not None:
        lock_res = lock.try_acquire()
        if not lock_res.acquired:
            payload = _build_standby_payload(
                iface=iface,
                reason=lock_res.reason or STANDBY_LOCK_CONTENDED,
                detail=f"lock_path={lock_res.lock_path},owner_pid={lock_res.owner_pid}",
                grid_config=cfg,
                source_mode="pcap" if pcap_path else "monitor",
            )
            _persist_state_nonfatal(resolved_state, payload)
            return payload

    writer = (
        RotatingJsonlWriter(
            resolved_events,
            max_total_bytes=DEFAULT_MAX_JSONL_BYTES,
            backup_count=DEFAULT_JSONL_BACKUPS,
        )
        if resolved_events
        else None
    )

    try:
        monitor_status: Optional[MonitorInterfaceStatus] = None
        source_mode = "custom"
        src = packet_source

        if src is None:
            if pcap_path is not None:
                source_mode = "pcap"
                src = PcapPacketSource(pcap_path)
            else:
                source_mode = "monitor"
                monitor_status = check_monitor_interface(iface, sys_net_dir=sys_net_dir)
                if not monitor_status.available:
                    payload = _build_standby_payload(
                        iface=iface,
                        reason=monitor_status.reason,
                        detail=monitor_status.detail,
                        monitor_status=monitor_status,
                        grid_config=cfg,
                        source_mode=source_mode,
                    )
                    _persist_state_nonfatal(resolved_state, payload)
                    return payload
                src = RawPacketSource(
                    iface=monitor_status.iface,
                    settle_timeout_s=0.5,
                    sys_net_dir=sys_net_dir,
                )

        try:
            src.open()
        except PcapFormatError as exc:
            payload = _build_standby_payload(
                iface=iface,
                reason=exc.reason,
                detail=str(exc),
                monitor_status=monitor_status,
                grid_config=cfg,
                source_mode=source_mode,
            )
            _persist_state_nonfatal(resolved_state, payload)
            return payload
        except OSError as exc:
            payload = _build_standby_payload(
                iface=iface,
                reason=REASON_RAW_SOCKET_UNAVAILABLE,
                detail=f"{type(exc).__name__}:{exc.errno}:{exc}",
                monitor_status=monitor_status,
                grid_config=cfg,
                source_mode=source_mode,
            )
            _persist_state_nonfatal(resolved_state, payload)
            return payload

        stop_flag = False
        prev_sigint = None
        prev_sigterm = None

        def _handle_stop(_signum: int, _frame: Any) -> None:
            nonlocal stop_flag
            stop_flag = True

        if install_signal_handlers:
            try:
                prev_sigint = signal.signal(signal.SIGINT, _handle_stop)
                prev_sigterm = signal.signal(signal.SIGTERM, _handle_stop)
            except ValueError:
                install_signal_handlers = False

        tracker = TransmitterWindowTracker(target_hz=valid_hz)
        if resolved_baseline:
            saved_base = load_json_opt(resolved_baseline)
            if isinstance(saved_base, Mapping) and isinstance(
                saved_base.get("transmitters"), Mapping
            ):
                tracker.load_baselines(saved_base["transmitters"])

        engine = RfTomography3DEngine(cfg, tracker=tracker)
        step_s = 1.0 / valid_hz
        start_mono = time.monotonic()
        deadline = start_mono + valid_duration
        first_pkt_ts: Optional[float] = None
        last_update_ts: Optional[float] = None
        last_snapshot: Optional[Dict[str, Any]] = None

        try:
            while not stop_flag:
                if source_mode != "pcap" and time.monotonic() >= deadline:
                    break
                pkt_item = src.recv(poll_timeout_s)
                if pkt_item is None:
                    if isinstance(src, PcapPacketSource) and src.exhausted:
                        break
                    if source_mode != "pcap" and time.monotonic() >= deadline:
                        break
                    continue

                pkt_ts, raw_bytes = pkt_item
                frame = parse_radiotap_frame(raw_bytes, ts=pkt_ts)
                if frame is None:
                    continue

                if first_pkt_ts is None:
                    first_pkt_ts = frame.ts
                in_cal = valid_calibrate > 0.0 and (frame.ts - first_pkt_ts) <= valid_calibrate
                tracker.ingest_frame(frame, calibrate=in_cal)

                if last_update_ts is None or (frame.ts - last_update_ts) >= step_s:
                    imu = read_imu_anchor(
                        state_file=sensor_state_file,
                        jsonl_file=sensor_jsonl_file,
                        now=frame.ts,
                    )
                    lte = read_lte_dual_antenna_adapter(
                        lte_dir=lte_dir,
                        state_file=lte_state_file,
                        now=frame.ts,
                    )
                    rtl = read_rtl_ambient_adapter(rtl_dir=rtl_dir, now=frame.ts)
                    snap = engine.update(
                        now=frame.ts,
                        imu_anchor=imu,
                        lte_adapter=lte,
                        rtl_adapter=rtl,
                    )
                    snap["source_mode"] = source_mode
                    snap["iface"] = iface
                    last_snapshot = snap
                    last_update_ts = frame.ts
                    if writer is not None:
                        writer.try_append(snap)
        finally:
            try:
                src.close()
            except Exception:
                pass
            if install_signal_handlers:
                if prev_sigint is not None:
                    signal.signal(signal.SIGINT, prev_sigint)
                if prev_sigterm is not None:
                    signal.signal(signal.SIGTERM, prev_sigterm)

        if last_snapshot is None:
            if tracker.frames_ingested > 0:
                ref_ts = first_pkt_ts if first_pkt_ts is not None else time.time()
                imu = read_imu_anchor(
                    state_file=sensor_state_file,
                    jsonl_file=sensor_jsonl_file,
                    now=ref_ts,
                )
                lte = read_lte_dual_antenna_adapter(
                    lte_dir=lte_dir,
                    state_file=lte_state_file,
                    now=ref_ts,
                )
                rtl = read_rtl_ambient_adapter(rtl_dir=rtl_dir, now=ref_ts)
                last_snapshot = engine.update(
                    now=ref_ts,
                    imu_anchor=imu,
                    lte_adapter=lte,
                    rtl_adapter=rtl,
                )
                last_snapshot["source_mode"] = source_mode
                last_snapshot["iface"] = iface
            else:
                last_snapshot = _build_standby_payload(
                    iface=iface,
                    reason=REASON_NO_RADIOTAP_FRAMES,
                    detail="No valid management/data radiotap frames observed",
                    monitor_status=monitor_status,
                    grid_config=cfg,
                    source_mode=source_mode,
                )

        if resolved_baseline and tracker.baselines:
            _persist_state_nonfatal(
                resolved_baseline,
                {
                    "module": MODULE_NAME,
                    "utc": utc_iso(),
                    **tracker.baseline_summary(),
                },
            )
        _persist_state_nonfatal(resolved_state, last_snapshot)
        return last_snapshot
    finally:
        if lock is not None:
            lock.release()


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Isolated packet-level radiotap 3D RF tomography lab pipeline "
            "(mon0 AR9271 / prima con_mode=4 / offline radiotap PCAP)."
        )
    )
    parser.add_argument(
        "--iface",
        default=DEFAULT_IFACE,
        help=f"Monitor-mode interface name (default: {DEFAULT_IFACE}; use wlan0 for prima con_mode=4).",
    )
    parser.add_argument(
        "--pcap",
        default=None,
        help="Optional offline radiotap .pcap capture file (DLT_IEEE802_11_RADIO=127).",
    )
    parser.add_argument(
        "--check-monitor",
        action="store_true",
        help="Check monitor interface availability and exit with structured JSON status.",
    )
    parser.add_argument(
        "--duration-s",
        type=argparse_bounded_float(min_value=0.001, max_value=MAX_DURATION_S, name="duration-s"),
        default=DEFAULT_DURATION_S,
        help=f"Bounded capture duration in seconds (default: {DEFAULT_DURATION_S}, max: {MAX_DURATION_S}).",
    )
    parser.add_argument(
        "--calibrate-s",
        type=float,
        default=0.0,
        help="Initial stationary baseline calibration duration in seconds (default: 0.0).",
    )
    parser.add_argument(
        "--target-hz",
        type=argparse_bounded_float(min_value=MIN_TARGET_HZ, max_value=MAX_TARGET_HZ, name="target-hz"),
        default=DEFAULT_TARGET_HZ,
        help=f"Per-transmitter sliding-window cadence in Hz [{MIN_TARGET_HZ}, {MAX_TARGET_HZ}] (default: {DEFAULT_TARGET_HZ}).",
    )
    parser.add_argument("--room-x", type=argparse_positive_float, default=DEFAULT_ROOM_X_M)
    parser.add_argument("--room-y", type=argparse_positive_float, default=DEFAULT_ROOM_Y_M)
    parser.add_argument("--room-z", type=argparse_positive_float, default=DEFAULT_ROOM_Z_M)
    parser.add_argument("--grid-nx", type=int, default=DEFAULT_GRID_NX)
    parser.add_argument("--grid-ny", type=int, default=DEFAULT_GRID_NY)
    parser.add_argument("--grid-nz", type=int, default=DEFAULT_GRID_NZ)
    parser.add_argument("--state-file", default=DEFAULT_STATE_FILE)
    parser.add_argument("--events-file", default=DEFAULT_EVENTS_FILE)
    parser.add_argument("--baseline-file", default=DEFAULT_BASELINE_FILE)
    parser.add_argument("--lockfile", default=DEFAULT_LOCKFILE)
    parser.add_argument("--sensor-state-file", default=DEFAULT_SENSOR_STATE_FILE)
    parser.add_argument("--sensor-jsonl-file", default=DEFAULT_SENSOR_JSONL_FILE)
    parser.add_argument("--lte-dir", default=DEFAULT_LTE_DIR)
    parser.add_argument("--lte-state-file", default=DEFAULT_LTE_STATE_FILE)
    parser.add_argument("--rtl-dir", default=DEFAULT_RTL_DIR)
    parser.add_argument("--sys-net-dir", default=DEFAULT_SYS_NET_DIR)
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit compact JSON output to stdout.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.check_monitor:
        mon = check_monitor_interface(args.iface, sys_net_dir=args.sys_net_dir)
        print(json.dumps(mon.to_dict(), indent=None if args.json else 2, sort_keys=True))
        return 0 if mon.available else 0

    grid_cfg = VoxelGridConfig(
        size_x_m=args.room_x,
        size_y_m=args.room_y,
        size_z_m=args.room_z,
        nx=args.grid_nx,
        ny=args.grid_ny,
        nz=args.grid_nz,
    )
    result = run_tomography(
        iface=args.iface,
        pcap_path=args.pcap,
        duration_s=args.duration_s,
        calibrate_s=args.calibrate_s,
        target_hz=args.target_hz,
        grid_config=grid_cfg,
        state_file=args.state_file,
        events_file=args.events_file,
        baseline_file=args.baseline_file,
        lockfile=args.lockfile,
        sensor_state_file=args.sensor_state_file,
        sensor_jsonl_file=args.sensor_jsonl_file,
        lte_dir=args.lte_dir,
        lte_state_file=args.lte_state_file,
        rtl_dir=args.rtl_dir,
        sys_net_dir=args.sys_net_dir,
        install_signal_handlers=True,
    )
    print(json.dumps(result, indent=None if args.json else 2, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
