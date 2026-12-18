"""Pure-Python Linux evdev input_event parser and EV_ABS/SYN_REPORT frame assembler."""
from __future__ import annotations

import dataclasses
import errno
import os
import struct
from typing import Dict, List, Optional, Tuple

# Linux input event struct on 64-bit platforms (arm64 / x86_64):
# struct input_event { struct timeval time; __u16 type; __u16 code; __s32 value; };
INPUT_EVENT_STRUCT = struct.Struct("<qqHHi")
INPUT_EVENT_SIZE = INPUT_EVENT_STRUCT.size  # 24 bytes

# Event types
EV_SYN = 0x00
EV_ABS = 0x03

# Sync codes
SYN_REPORT = 0x00
SYN_DROPPED = 0x03

# Common ABS axis codes
ABS_X = 0x00
ABS_Y = 0x01
ABS_Z = 0x02
ABS_RX = 0x03
ABS_RY = 0x04
ABS_RZ = 0x05
ABS_PRESSURE = 0x18
ABS_MISC = 0x28

VECTOR_AXIS_MAP: Dict[int, str] = {
    ABS_X: "x",
    ABS_Y: "y",
    ABS_Z: "z",
    ABS_RX: "x",
    ABS_RY: "y",
    ABS_RZ: "z",
}

PRESSURE_AXIS_CODES = (ABS_PRESSURE, ABS_X, ABS_MISC)


@dataclasses.dataclass(frozen=True)
class InputEvent:
    """Decoded Linux input_event record."""

    ts: float
    ev_type: int
    code: int
    value: int


@dataclasses.dataclass(frozen=True)
class Vector3Sample:
    """Complete 3-axis sample assembled on SYN_REPORT."""

    ts: float
    raw_x: int
    raw_y: int
    raw_z: int
    x: float
    y: float
    z: float
    unit: str


@dataclasses.dataclass(frozen=True)
class ScalarSample:
    """Complete 1-axis scalar sample (e.g. barometric pressure) assembled on SYN_REPORT."""

    ts: float
    raw: int
    value: float
    unit: str


def pack_input_event(ts: float, ev_type: int, code: int, value: int) -> bytes:
    """Pack a Linux 64-bit input_event struct (useful for fixtures and tests)."""
    sec = int(ts)
    usec = int(round((ts - sec) * 1_000_000))
    if usec >= 1_000_000:
        sec += 1
        usec -= 1_000_000
    return INPUT_EVENT_STRUCT.pack(sec, usec, ev_type, code, value)


def unpack_input_event(data: bytes) -> Optional[InputEvent]:
    """Unpack a single 24-byte input_event buffer."""
    if len(data) < INPUT_EVENT_SIZE:
        return None
    sec, usec, ev_type, code, value = INPUT_EVENT_STRUCT.unpack_from(data, 0)
    return InputEvent(
        ts=float(sec) + float(usec) / 1_000_000.0,
        ev_type=ev_type,
        code=code,
        value=value,
    )


def unpack_input_events(buffer: bytes) -> List[InputEvent]:
    """Unpack all complete 24-byte input_event records from buffer."""
    events: List[InputEvent] = []
    usable = (len(buffer) // INPUT_EVENT_SIZE) * INPUT_EVENT_SIZE
    for offset in range(0, usable, INPUT_EVENT_SIZE):
        sec, usec, ev_type, code, value = INPUT_EVENT_STRUCT.unpack_from(
            buffer, offset
        )
        events.append(
            InputEvent(
                ts=float(sec) + float(usec) / 1_000_000.0,
                ev_type=ev_type,
                code=code,
                value=value,
            )
        )
    return events


class EvdevVectorAssembler:
    """Tracks EV_ABS ABS_X/ABS_Y/ABS_Z values until EV_SYN (SYN_REPORT).

    Linux evdev suppresses unchanged axis values between SYN_REPORT frames, so
    this assembler retains the latest known value per axis once populated and
    emits a complete Vector3Sample on every SYN_REPORT where at least one axis
    updated and all three axes have been observed. SYN_DROPPED resets pending
    state until a clean frame arrives.
    """

    def __init__(
        self,
        scale: float = 1.0,
        unit: str = "raw",
        offset: Tuple[float, float, float] = (0.0, 0.0, 0.0),
    ) -> None:
        self.scale = float(scale)
        self.unit = unit
        self.offset = offset
        self._axes: Dict[str, int] = {}
        self._dirty = False
        self._dropped = False

    def reset(self) -> None:
        self._axes.clear()
        self._dirty = False
        self._dropped = False

    def feed(self, event: InputEvent) -> Optional[Vector3Sample]:
        if event.ev_type == EV_ABS:
            axis = VECTOR_AXIS_MAP.get(event.code)
            if axis is not None:
                self._axes[axis] = event.value
                self._dirty = True
            return None

        if event.ev_type == EV_SYN:
            if event.code == SYN_DROPPED:
                self._axes.clear()
                self._dirty = False
                self._dropped = True
                return None

            if event.code == SYN_REPORT:
                if self._dropped:
                    # Wait for a full fresh 3-axis frame after a drop
                    if len(self._axes) < 3:
                        self._dirty = False
                        return None
                    self._dropped = False

                if self._dirty and len(self._axes) == 3:
                    self._dirty = False
                    rx = self._axes["x"]
                    ry = self._axes["y"]
                    rz = self._axes["z"]
                    return Vector3Sample(
                        ts=event.ts,
                        raw_x=rx,
                        raw_y=ry,
                        raw_z=rz,
                        x=(rx + self.offset[0]) * self.scale,
                        y=(ry + self.offset[1]) * self.scale,
                        z=(rz + self.offset[2]) * self.scale,
                        unit=self.unit,
                    )
                self._dirty = False
        return None


class EvdevScalarAssembler:
    """Tracks single-axis EV_ABS pressure events until EV_SYN (SYN_REPORT)."""

    def __init__(
        self,
        scale: float = 1.0,
        unit: str = "hPa",
        offset: float = 0.0,
        codes: Tuple[int, ...] = PRESSURE_AXIS_CODES,
    ) -> None:
        self.scale = float(scale)
        self.unit = unit
        self.offset = float(offset)
        self.codes = codes
        self._value: Optional[int] = None
        self._dirty = False

    def reset(self) -> None:
        self._value = None
        self._dirty = False

    def feed(self, event: InputEvent) -> Optional[ScalarSample]:
        if event.ev_type == EV_ABS and event.code in self.codes:
            self._value = event.value
            self._dirty = True
            return None

        if event.ev_type == EV_SYN:
            if event.code == SYN_DROPPED:
                self.reset()
                return None
            if event.code == SYN_REPORT and self._dirty and self._value is not None:
                self._dirty = False
                raw = self._value
                return ScalarSample(
                    ts=event.ts,
                    raw=raw,
                    value=(raw + self.offset) * self.scale,
                    unit=self.unit,
                )
        return None


def read_nonblocking_events(fd: int, max_events: int = 64) -> List[InputEvent]:
    """Read available input_event records from a non-blocking fd.

    Returns an empty list on EAGAIN/EWOULDBLOCK. Raises OSError on real device
    errors (ENODEV, EIO, EBADF) so callers can trigger self-healing recovery.
    """
    try:
        chunk = os.read(fd, INPUT_EVENT_SIZE * max_events)
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
            return []
        raise
    if not chunk:
        return []
    return unpack_input_events(chunk)
