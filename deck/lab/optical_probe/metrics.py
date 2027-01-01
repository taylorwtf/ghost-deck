"""Pure Python stdlib optical luminance and frame-difference motion metrics.

Computes bounded scalar metrics (mean luminance, luminance std, and
frame-difference motion energy) from compact luma grids or raw V4L2 buffers
without requiring third-party imaging libraries or storing raw photographs.

ZERO-MOCK: Never invents metrics for empty or malformed frames.
"""

from __future__ import annotations

import base64
import math
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Tuple

from deck.lab.validation import (
    parse_finite_float,
    require_non_negative_float,
)

DEFAULT_MAX_GRID_W = 32
DEFAULT_MAX_GRID_H = 24
DEFAULT_MOTION_PIXEL_THRESHOLD = 8.0

_LUMA_DIRECT_FORMATS: FrozenSet[str] = frozenset(
    ("GREY", "Y800", "Y8", "NV12", "NV21", "YU12", "YV12", "I420")
)
_YUYV_FORMATS: FrozenSet[str] = frozenset(("YUYV", "YUY2"))
_UYVY_FORMATS: FrozenSet[str] = frozenset(("UYVY",))
_RGB24_FORMATS: FrozenSet[str] = frozenset(("RGB3", "RGB24"))
_BGR24_FORMATS: FrozenSet[str] = frozenset(("BGR3", "BGR24"))

SUPPORTED_PIXEL_FORMATS: FrozenSet[str] = (
    _LUMA_DIRECT_FORMATS
    | _YUYV_FORMATS
    | _UYVY_FORMATS
    | _RGB24_FORMATS
    | _BGR24_FORMATS
)


def is_supported_pixel_format(pixel_format: Optional[str]) -> bool:
    """Return True if ``pixel_format`` is decoded by ``extract_luma_grid_from_buffer``."""
    if not isinstance(pixel_format, str):
        return False
    return pixel_format.strip().upper() in SUPPORTED_PIXEL_FORMATS


def extract_luma_grid_from_buffer(
    raw: bytes,
    width: int,
    height: int,
    pixel_format: str,
    *,
    max_grid_w: int = DEFAULT_MAX_GRID_W,
    max_grid_h: int = DEFAULT_MAX_GRID_H,
    bytesperline: int = 0,
) -> Optional[Tuple[int, int, List[int]]]:
    """Decode a raw camera buffer into a compact downsampled 8-bit luma grid.

    Supported fourcc formats:
    - ``GREY`` / ``Y800`` / ``Y8``: 1 byte per pixel (luma directly).
    - ``NV12`` / ``NV21`` / ``YU12`` / ``YV12`` / ``I420``: planar/semi-planar
      YUV where the first ``stride * height`` bytes are the full-res Y plane.
    - ``YUYV`` / ``YUY2`` / ``UYVY``: packed 4:2:2 (2 bytes per pixel).
    - ``RGB3`` / ``RGB24`` / ``BGR3`` / ``BGR24``: 3 bytes per pixel.

    When ``bytesperline`` is at least the minimum byte width for the format,
    row offsets are computed using ``bytesperline`` and buffers shorter than
    ``bytesperline * height`` return ``None``.

    Returns ``(grid_w, grid_h, flat_luma_list)`` or ``None`` if the buffer is
    truncated or the pixel format is unsupported.
    """
    if width <= 0 or height <= 0 or not raw:
        return None

    bpl = (
        int(bytesperline)
        if bytesperline is not None and not isinstance(bytesperline, bool)
        else 0
    )
    fmt = (pixel_format or "").strip().upper()
    step_x = max(1, width // max(1, max_grid_w))
    step_y = max(1, height // max(1, max_grid_h))

    xs = range(0, width, step_x)
    ys = range(0, height, step_y)
    grid_w = len(xs)
    grid_h = len(ys)
    luma: List[int] = []

    if fmt in _LUMA_DIRECT_FORMATS:
        min_row_bytes = width
        stride = bpl if bpl >= min_row_bytes else min_row_bytes
        needed = stride * height
        if len(raw) < needed:
            return None
        for y in ys:
            row_off = y * stride
            for x in xs:
                luma.append(raw[row_off + x])
        return grid_w, grid_h, luma

    if fmt in _YUYV_FORMATS:
        min_row_bytes = width * 2
        stride = bpl if bpl >= min_row_bytes else min_row_bytes
        needed = stride * height
        if len(raw) < needed:
            return None
        for y in ys:
            row_off = y * stride
            for x in xs:
                luma.append(raw[row_off + x * 2])
        return grid_w, grid_h, luma

    if fmt in _UYVY_FORMATS:
        min_row_bytes = width * 2
        stride = bpl if bpl >= min_row_bytes else min_row_bytes
        needed = stride * height
        if len(raw) < needed:
            return None
        for y in ys:
            row_off = y * stride
            for x in xs:
                luma.append(raw[row_off + x * 2 + 1])
        return grid_w, grid_h, luma

    if fmt in _RGB24_FORMATS:
        min_row_bytes = width * 3
        stride = bpl if bpl >= min_row_bytes else min_row_bytes
        needed = stride * height
        if len(raw) < needed:
            return None
        for y in ys:
            row_off = y * stride
            for x in xs:
                idx = row_off + x * 3
                r, g, b = raw[idx], raw[idx + 1], raw[idx + 2]
                y_val = int(round(0.299 * r + 0.587 * g + 0.114 * b))
                luma.append(max(0, min(255, y_val)))
        return grid_w, grid_h, luma

    if fmt in _BGR24_FORMATS:
        min_row_bytes = width * 3
        stride = bpl if bpl >= min_row_bytes else min_row_bytes
        needed = stride * height
        if len(raw) < needed:
            return None
        for y in ys:
            row_off = y * stride
            for x in xs:
                idx = row_off + x * 3
                b, g, r = raw[idx], raw[idx + 1], raw[idx + 2]
                y_val = int(round(0.299 * r + 0.587 * g + 0.114 * b))
                luma.append(max(0, min(255, y_val)))
        return grid_w, grid_h, luma

    return None


def decode_luma_grid_payload(
    payload: Any,
    *,
    max_pixels: int = 4096,
) -> Optional[List[float]]:
    """Parse a bounded luma grid from a Camera2 bridge JSON payload.

    Accepts either:
    - A flat list of numbers in ``[0, 255]``
    - A 2D list of rows of numbers in ``[0, 255]``
    - A base64-encoded string of 8-bit unsigned luma bytes
    """
    if isinstance(payload, str):
        try:
            raw = base64.b64decode(payload, validate=True)
        except Exception:
            return None
        if not raw or len(raw) > max_pixels:
            return None
        return [float(b) for b in raw]

    if isinstance(payload, list):
        if not payload:
            return None
        flat: List[float] = []
        if isinstance(payload[0], list):
            for row in payload:
                if not isinstance(row, list):
                    return None
                for val in row:
                    if isinstance(val, bool) or not isinstance(val, (int, float)):
                        return None
                    fval = float(val)
                    if not math.isfinite(fval) or not (0.0 <= fval <= 255.0):
                        return None
                    flat.append(fval)
                    if len(flat) > max_pixels:
                        return None
        else:
            for val in payload:
                if isinstance(val, bool) or not isinstance(val, (int, float)):
                    return None
                fval = float(val)
                if not math.isfinite(fval) or not (0.0 <= fval <= 255.0):
                    return None
                flat.append(fval)
                if len(flat) > max_pixels:
                    return None
        return flat if flat else None

    return None


def compute_luminance_stats(luma: Sequence[float]) -> Optional[Dict[str, float]]:
    """Compute scalar luminance statistics over an 8-bit luma grid ``[0, 255]``."""
    n = len(luma)
    if n == 0:
        return None
    values: List[float] = []
    total = 0.0
    min_v: Optional[float] = None
    max_v: Optional[float] = None
    for v in luma:
        fv = parse_finite_float(v)
        if fv is None:
            return None
        values.append(fv)
        total += fv
        if min_v is None or fv < min_v:
            min_v = fv
        if max_v is None or fv > max_v:
            max_v = fv
    assert min_v is not None and max_v is not None
    mean = total / n
    if not math.isfinite(mean):
        return None
    try:
        var = sum((fv - mean) ** 2 for fv in values) / n
    except OverflowError:
        return None
    if not math.isfinite(var):
        return None
    return {
        "mean_luma": round(mean, 4),
        "min_luma": round(min_v, 4),
        "max_luma": round(max_v, 4),
        "luma_std": round(math.sqrt(var), 4),
        "pixel_count": n,
    }


def compute_motion_energy(
    prev_luma: Optional[Sequence[float]],
    curr_luma: Optional[Sequence[float]],
    *,
    pixel_threshold: float = DEFAULT_MOTION_PIXEL_THRESHOLD,
) -> Optional[Dict[str, float]]:
    """Compute frame-difference motion energy between two equal-sized luma grids.

    Returns ``None`` if ``prev_luma`` is absent or dimensions do not match
    (ZERO-MOCK: never fabricates motion on the first frame).
    """
    thresh = require_non_negative_float(pixel_threshold, "pixel_threshold")
    if prev_luma is None or curr_luma is None:
        return None
    n = len(curr_luma)
    if n == 0 or len(prev_luma) != n:
        return None

    abs_sum = 0.0
    max_delta = 0.0
    changed = 0

    for p, c in zip(prev_luma, curr_luma):
        fp = parse_finite_float(p)
        fc = parse_finite_float(c)
        if fp is None or fc is None:
            return None
        d = abs(fc - fp)
        if not math.isfinite(d):
            return None
        abs_sum += d
        if d > max_delta:
            max_delta = d
        if d >= thresh:
            changed += 1

    motion_energy = abs_sum / n
    if not math.isfinite(motion_energy):
        return None

    return {
        "motion_energy": round(motion_energy, 4),
        "max_pixel_delta": round(max_delta, 4),
        "changed_fraction": round(changed / n, 4),
    }
