"""Pure-Python 9-DOF complementary orientation filter and tilt-compensated compass.

Coordinate convention (right-handed body frame):
  +X: forward (points Magnetic North when heading_deg == 0)
  +Y: left    (points Magnetic West when heading_deg == 0)
  +Z: up      (stationary flat accelerometer reads (0, 0, +9.81) m/s^2)

Angles:
  roll_deg:    rotation about +X in degrees [-180, 180]
  pitch_deg:   rotation about +Y in degrees [-90, 90]
  heading_deg: clockwise compass bearing from Magnetic North in [0, 360)
               (0=N, 90=E, 180=S, 270=W)

ZERO-MOCK policy:
  - pitch_deg and roll_deg remain None until real accelerometer data arrives.
  - heading_deg remains None until real magnetometer data arrives.
  - pressure_hpa and altitude_m remain None unless real barometer data arrives.
"""
from __future__ import annotations

import dataclasses
import math
import os
import sys
from typing import Optional, Tuple

try:
    from deck.lab.validation import (
        require_bounded_float,
        require_finite_float,
        require_positive_float,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from validation import (  # type: ignore
        require_bounded_float,
        require_finite_float,
        require_positive_float,
    )

from . import (
    COORDINATE_FRAME_ANDROID_SENSOR_MANAGER,
    COORDINATE_FRAME_BODY_FLU,
    DEFAULT_BRIDGE_COORDINATE_FRAME,
    DEFAULT_MOUNT_ORIENTATION,
    normalize_mount_orientation,
)

STANDARD_GRAVITY_MPS2 = 9.80665
SEA_LEVEL_PRESSURE_HPA = 1013.25
GIMBAL_COS_PITCH_FLOOR = 0.05


def remap_vector_to_body_frame(
    x: float,
    y: float,
    z: float,
    *,
    coordinate_frame: str = DEFAULT_BRIDGE_COORDINATE_FRAME,
    mount_orientation: str = DEFAULT_MOUNT_ORIENTATION,
) -> Tuple[float, float, float]:
    """Transform a 3D sensor vector into Complementary9DOFFilter body_flu frame.

    Every transform is strictly right-handed (determinant +1) about +Z so
    gyroscope right-hand-rule signs stay consistent with accelerometer tilt
    and magnetometer heading:
      - body_flu: pass-through (x, y, z)
      - android_sensor_manager:
          portrait:           ( y, -x,  z)
          landscape:          ( x,  y,  z)
          portrait_inverted:  (-y,  x,  z)
          landscape_inverted: (-x, -y,  z)
    """
    if not isinstance(coordinate_frame, str):
        raise ValueError(f"Unsupported coordinate_frame: {coordinate_frame!r}")
    frame = coordinate_frame.strip().lower()
    if frame == COORDINATE_FRAME_BODY_FLU:
        return (float(x) + 0.0, float(y) + 0.0, float(z) + 0.0)
    if frame != COORDINATE_FRAME_ANDROID_SENSOR_MANAGER:
        raise ValueError(f"Unsupported coordinate_frame: {coordinate_frame!r}")

    orientation = normalize_mount_orientation(mount_orientation)
    fx, fy, fz = float(x), float(y), float(z)
    if orientation == "portrait":
        bx, by, bz = fy, -fx, fz
    elif orientation == "landscape":
        bx, by, bz = fx, fy, fz
    elif orientation == "portrait_inverted":
        bx, by, bz = -fy, fx, fz
    else:  # landscape_inverted
        bx, by, bz = -fx, -fy, fz
    return (bx + 0.0, by + 0.0, bz + 0.0)


def vector_norm(x: float, y: float, z: float) -> float:
    return math.sqrt(x * x + y * y + z * z)


def wrap_angle_deg(angle_deg: float) -> float:
    """Normalize an angle into [0.0, 360.0)."""
    wrapped = angle_deg % 360.0
    if wrapped >= 360.0 or wrapped == -0.0:
        wrapped = 0.0
    return wrapped


def shortest_angle_delta_rad(target: float, current: float) -> float:
    """Return signed shortest angular difference (target - current) in [-pi, pi]."""
    diff = (target - current + math.pi) % (2.0 * math.pi) - math.pi
    return diff


def wrap_angle_rad(angle_rad: float) -> float:
    """Normalize an angle in radians into [-pi, pi]."""
    return shortest_angle_delta_rad(angle_rad, 0.0)


def accel_to_roll_pitch_rad(ax: float, ay: float, az: float) -> Optional[Tuple[float, float]]:
    """Compute (roll_rad, pitch_rad) from an accelerometer vector in m/s^2."""
    if not (math.isfinite(ax) and math.isfinite(ay) and math.isfinite(az)):
        return None
    mag = vector_norm(ax, ay, az)
    if not math.isfinite(mag) or mag < 1e-6:
        return None
    roll = math.atan2(ay, az)
    pitch = math.atan2(-ax, math.sqrt(ay * ay + az * az))
    if not (math.isfinite(roll) and math.isfinite(pitch)):
        return None
    return (roll, pitch)


def tilt_compensated_heading_rad(
    mx: float,
    my: float,
    mz: float,
    roll_rad: float,
    pitch_rad: float,
) -> Optional[float]:
    """Compute tilt-compensated clockwise heading in radians [0, 2*pi).

    Un-rotates body-frame magnetic vector back to horizontal plane via
    R_y(-pitch) * R_x(-roll) * m_body.
    """
    if not (
        math.isfinite(mx)
        and math.isfinite(my)
        and math.isfinite(mz)
        and math.isfinite(roll_rad)
        and math.isfinite(pitch_rad)
    ):
        return None
    mag = vector_norm(mx, my, mz)
    if not math.isfinite(mag) or mag < 1e-6:
        return None
    cos_r = math.cos(roll_rad)
    sin_r = math.sin(roll_rad)
    cos_p = math.cos(pitch_rad)
    sin_p = math.sin(pitch_rad)

    xh = mx * cos_p + my * sin_r * sin_p + mz * cos_r * sin_p
    yh = my * cos_r - mz * sin_r
    if not (math.isfinite(xh) and math.isfinite(yh)):
        return None
    if abs(xh) < 1e-9 and abs(yh) < 1e-9:
        return None
    heading = math.atan2(yh, xh)
    if heading < 0.0:
        heading += 2.0 * math.pi
    return heading


def pressure_to_altitude_m(
    pressure_hpa: float,
    sea_level_hpa: float = SEA_LEVEL_PRESSURE_HPA,
) -> Optional[float]:
    """Compute barometric altitude in meters using the standard hypsometric formula."""
    if not (math.isfinite(pressure_hpa) and math.isfinite(sea_level_hpa)):
        return None
    if pressure_hpa <= 0.0 or sea_level_hpa <= 0.0:
        return None
    alt = 44330.0 * (1.0 - (pressure_hpa / sea_level_hpa) ** (1.0 / 5.255))
    if not math.isfinite(alt):
        return None
    return alt


@dataclasses.dataclass
class FusionOutput:
    """Snapshot of fused orientation and optional barometric altitude."""

    pitch_deg: Optional[float]
    roll_deg: Optional[float]
    heading_deg: Optional[float]
    gravity_mps2: Optional[float]
    pressure_hpa: Optional[float]
    altitude_m: Optional[float]
    altitude_delta_m: Optional[float]


class Complementary9DOFFilter:
    """Offline-first 9-DOF complementary filter in pure Python.

    Parameters:
      alpha:       Gyro weight for roll/pitch fusion (0.0..1.0, default 0.96).
      mag_alpha:   Gyro weight for yaw/heading fusion (0.0..1.0, default 0.92).
      max_dt:      Maximum integration step in seconds to avoid jumps on stalls.
      declination_deg: Optional magnetic declination offset in degrees.
    """

    def __init__(
        self,
        alpha: float = 0.96,
        mag_alpha: float = 0.92,
        max_dt: float = 0.5,
        declination_deg: float = 0.0,
    ) -> None:
        self.alpha = require_bounded_float(
            alpha, "alpha", min_value=0.0, max_value=1.0, clamp=True
        )
        self.mag_alpha = require_bounded_float(
            mag_alpha, "mag_alpha", min_value=0.0, max_value=1.0, clamp=True
        )
        self.max_dt = require_positive_float(max_dt, "max_dt")
        self.declination_deg = require_finite_float(declination_deg, "declination_deg")

        self._roll_rad: Optional[float] = None
        self._pitch_rad: Optional[float] = None
        self._heading_rad: Optional[float] = None
        self._gravity_mps2: Optional[float] = None
        self._last_gyro_ts: Optional[float] = None

        self._pressure_hpa: Optional[float] = None
        self._baseline_altitude_m: Optional[float] = None
        self._altitude_m: Optional[float] = None

    def update_accel(self, ax: float, ay: float, az: float) -> None:
        """Update roll/pitch estimate from accelerometer reading in m/s^2."""
        if not (math.isfinite(ax) and math.isfinite(ay) and math.isfinite(az)):
            return
        norm = vector_norm(ax, ay, az)
        if not math.isfinite(norm):
            return
        self._gravity_mps2 = norm
        rp = accel_to_roll_pitch_rad(ax, ay, az)
        if rp is None:
            return
        roll_acc, pitch_acc = rp

        if self._roll_rad is None or self._pitch_rad is None:
            self._roll_rad = roll_acc
            self._pitch_rad = pitch_acc
            return

        # Gate accelerometer correction during strong linear acceleration
        if 0.5 * STANDARD_GRAVITY_MPS2 <= norm <= 1.5 * STANDARD_GRAVITY_MPS2:
            weight = 1.0 - self.alpha
            self._roll_rad = wrap_angle_rad(
                self._roll_rad + weight * shortest_angle_delta_rad(roll_acc, self._roll_rad)
            )
            self._pitch_rad += weight * (pitch_acc - self._pitch_rad)

    def update_gyro(self, gx: float, gy: float, gz: float, ts: float) -> None:
        """Integrate gyroscope angular rates (rad/s) into roll, pitch, and heading."""
        if not (
            math.isfinite(gx)
            and math.isfinite(gy)
            and math.isfinite(gz)
            and math.isfinite(ts)
        ):
            return
        if self._last_gyro_ts is None:
            self._last_gyro_ts = ts
            return
        dt = ts - self._last_gyro_ts
        self._last_gyro_ts = ts
        if not math.isfinite(dt) or dt <= 0.0 or dt > self.max_dt:
            return

        roll = self._roll_rad if self._roll_rad is not None else 0.0
        pitch = self._pitch_rad if self._pitch_rad is not None else 0.0
        sin_r = math.sin(roll)
        cos_r = math.cos(roll)
        sin_p = math.sin(pitch)
        cos_p = math.cos(pitch)
        safe_cos_p = max(abs(cos_p), GIMBAL_COS_PITCH_FLOOR)

        # Right-handed FLU ZYX Euler kinematics:
        #   roll_rate    = gx + (gy * sin(roll) + gz * cos(roll)) * tan(pitch)
        #   pitch_rate   = gy * cos(roll) - gz * sin(roll)
        #   heading_rate = -(gy * sin(roll) + gz * cos(roll)) / cos(pitch)
        yaw_proj = gy * sin_r + gz * cos_r
        roll_rate = gx + yaw_proj * (sin_p / safe_cos_p)
        pitch_rate = gy * cos_r - gz * sin_r
        heading_rate = -yaw_proj / safe_cos_p
        if not (
            math.isfinite(roll_rate)
            and math.isfinite(pitch_rate)
            and math.isfinite(heading_rate)
        ):
            return
        d_roll = roll_rate * dt
        d_pitch = pitch_rate * dt
        d_heading = heading_rate * dt
        if not (
            math.isfinite(d_roll)
            and math.isfinite(d_pitch)
            and math.isfinite(d_heading)
        ):
            return

        if self._roll_rad is not None and self._pitch_rad is not None:
            self._roll_rad = wrap_angle_rad(self._roll_rad + d_roll)
            self._pitch_rad = max(
                -math.pi / 2.0 + 1e-4,
                min(math.pi / 2.0 - 1e-4, self._pitch_rad + d_pitch),
            )

        if self._heading_rad is not None:
            # Clockwise heading increases when rotating negatively about +Z (up)
            self._heading_rad = (self._heading_rad + d_heading) % (2.0 * math.pi)

    def update_mag(self, mx: float, my: float, mz: float) -> None:
        """Update tilt-compensated compass heading from magnetometer in uT."""
        if not (math.isfinite(mx) and math.isfinite(my) and math.isfinite(mz)):
            return
        roll = self._roll_rad if self._roll_rad is not None else 0.0
        pitch = self._pitch_rad if self._pitch_rad is not None else 0.0
        mag_heading = tilt_compensated_heading_rad(mx, my, mz, roll, pitch)
        if mag_heading is None or not math.isfinite(mag_heading):
            return
        if self._heading_rad is None:
            self._heading_rad = mag_heading
            return
        delta = shortest_angle_delta_rad(mag_heading, self._heading_rad)
        self._heading_rad = (
            self._heading_rad + (1.0 - self.mag_alpha) * delta
        ) % (2.0 * math.pi)

    def update_pressure(self, pressure_hpa: float) -> None:
        """Update barometric pressure in hPa and compute relative altitude."""
        if not math.isfinite(pressure_hpa) or pressure_hpa <= 0.0:
            return
        alt = pressure_to_altitude_m(pressure_hpa)
        if alt is None or not math.isfinite(alt):
            return
        self._pressure_hpa = pressure_hpa
        self._altitude_m = alt
        if self._baseline_altitude_m is None:
            self._baseline_altitude_m = alt

    def snapshot(self) -> FusionOutput:
        """Return current fused orientation and optional barometer readings."""
        roll_deg = (
            round(math.degrees(self._roll_rad), 3)
            if self._roll_rad is not None
            else None
        )
        pitch_deg = (
            round(math.degrees(self._pitch_rad), 3)
            if self._pitch_rad is not None
            else None
        )
        heading_deg = (
            round(
                wrap_angle_deg(
                    math.degrees(self._heading_rad) + self.declination_deg
                ),
                3,
            )
            if self._heading_rad is not None
            else None
        )
        gravity = (
            round(self._gravity_mps2, 4)
            if self._gravity_mps2 is not None
            else None
        )
        pressure = (
            round(self._pressure_hpa, 3)
            if self._pressure_hpa is not None
            else None
        )
        altitude = (
            round(self._altitude_m, 3) if self._altitude_m is not None else None
        )
        alt_delta = (
            round(self._altitude_m - self._baseline_altitude_m, 3)
            if self._altitude_m is not None
            and self._baseline_altitude_m is not None
            else None
        )
        return FusionOutput(
            pitch_deg=pitch_deg,
            roll_deg=roll_deg,
            heading_deg=heading_deg,
            gravity_mps2=gravity,
            pressure_hpa=pressure,
            altitude_m=altitude,
            altitude_delta_m=alt_delta,
        )
