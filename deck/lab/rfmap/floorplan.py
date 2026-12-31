"""Shared offline 3D apartment floorplan geometry and Fresnel ellipsoid model.

Mirrors the 8 room polygons defined in ``deck/amap_es56.js:L81-L92`` extruded
to configurable ceiling height ``z_m`` with a stationary tablet anchor
``(x, y, z)`` and optional AP anchors for 3D Fresnel link-to-room intersection
scoring.

Guardrails:
- OFFLINE-FIRST: Python 3 standard library only (``math``, ``dataclasses``,
  ``json``); zero external dependencies and zero network calls.
- ZERO-MOCK: Optional AP anchors are never invented; if omitted, Fresnel
  weights cleanly evaluate to empty/neutral.
"""

from __future__ import annotations

import dataclasses
import json
import math
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

SPEED_OF_LIGHT_MPS = 299_792_458.0
DEFAULT_UNITS_PER_METER = 100.0
DEFAULT_CEILING_Z_M = 2.6
DEFAULT_PLAN_REV = 20261112
DEFAULT_GRID = 25
DEFAULT_TABLET_ANCHOR_M: Tuple[float, float, float] = (8.5, 5.5, 0.9)
DEFAULT_FRESNEL_SAMPLES = 32
DEFAULT_FRESNEL_ZONE_ORDER = 1

# Exact 8 apartment room polygons from deck/amap_es56.js:L81-L92
DEFAULT_AMAP_ROOMS: Tuple[Dict[str, Any], ...] = (
    {
        "id": "closet",
        "name": "Closet",
        "p": [[250, 0], [400, 0], [400, 200], [250, 200]],
    },
    {
        "id": "bathroom",
        "name": "Bathroom",
        "p": [[400, 0], [700, 0], [700, 250], [400, 250]],
    },
    {
        "id": "kitchen",
        "name": "Kitchen",
        "p": [[700, 0], [1000, 0], [1000, 250], [700, 250]],
    },
    {
        "id": "dining_room",
        "name": "Dining Room",
        "p": [[1000, 0], [1350, 0], [1350, 400], [1000, 400]],
    },
    {
        "id": "hallway",
        "name": "Hallway",
        "p": [[400, 250], [1000, 250], [1000, 400], [400, 400]],
    },
    {
        "id": "bedroom",
        "name": "Bedroom",
        "p": [[250, 200], [400, 200], [400, 400], [700, 400], [700, 800], [250, 800]],
    },
    {
        "id": "living_room",
        "name": "Living Room",
        "p": [[700, 400], [1350, 400], [1350, 800], [700, 800]],
    },
    {
        "id": "patio",
        "name": "Enclosed Patio",
        "p": [[0, 350], [250, 350], [250, 800], [0, 800]],
    },
)

ROOM_IDS: Tuple[str, ...] = tuple(r["id"] for r in DEFAULT_AMAP_ROOMS)


def polygon_area_2d(polygon: Sequence[Tuple[float, float]]) -> float:
    """Compute unsigned area of a simple 2D polygon via the shoelace formula."""
    n = len(polygon)
    if n < 3:
        return 0.0
    acc = 0.0
    for i in range(n):
        x1, y1 = polygon[i]
        x2, y2 = polygon[(i + 1) % n]
        acc += x1 * y2 - x2 * y1
    return abs(acc) * 0.5


def polygon_centroid_2d(polygon: Sequence[Tuple[float, float]]) -> Tuple[float, float]:
    """Compute geometric centroid of a simple 2D polygon (fallback: vertex mean)."""
    n = len(polygon)
    if n == 0:
        return (0.0, 0.0)
    if n < 3:
        return (
            sum(p[0] for p in polygon) / n,
            sum(p[1] for p in polygon) / n,
        )
    signed_area2 = 0.0
    cx = 0.0
    cy = 0.0
    for i in range(n):
        x1, y1 = polygon[i]
        x2, y2 = polygon[(i + 1) % n]
        cross = x1 * y2 - x2 * y1
        signed_area2 += cross
        cx += (x1 + x2) * cross
        cy += (y1 + y2) * cross
    if abs(signed_area2) < 1e-12:
        return (
            sum(p[0] for p in polygon) / n,
            sum(p[1] for p in polygon) / n,
        )
    factor = 1.0 / (3.0 * signed_area2)
    return (cx * factor, cy * factor)


def point_to_segment_distance_2d(
    px: float,
    py: float,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
) -> float:
    """Return Euclidean distance from point (px, py) to segment [(x1, y1), (x2, y2)]."""
    dx = x2 - x1
    dy = y2 - y1
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq <= 1e-12:
        return math.hypot(px - x1, py - y1)
    t = ((px - x1) * dx + (py - y1) * dy) / seg_len_sq
    t = max(0.0, min(1.0, t))
    proj_x = x1 + t * dx
    proj_y = y1 + t * dy
    return math.hypot(px - proj_x, py - proj_y)


def point_in_polygon_2d(
    x: float,
    y: float,
    polygon: Sequence[Tuple[float, float]],
    *,
    boundary_tol: float = 1e-9,
) -> bool:
    """Return True if (x, y) lies inside or on the boundary of a 2D polygon.

    Uses ray casting so concave polygons (such as the L-shaped ``bedroom``)
    are evaluated accurately.
    """
    n = len(polygon)
    if n < 3:
        return False
    inside = False
    for i in range(n):
        x1, y1 = polygon[i]
        x2, y2 = polygon[(i + 1) % n]
        if point_to_segment_distance_2d(x, y, x1, y1, x2, y2) <= boundary_tol:
            return True
        intersects = ((y1 > y) != (y2 > y)) and (
            x < (x2 - x1) * (y - y1) / (y2 - y1) + x1
        )
        if intersects:
            inside = not inside
    return inside


def distance_to_polygon_2d(
    x: float,
    y: float,
    polygon: Sequence[Tuple[float, float]],
) -> float:
    """Return 0.0 if (x, y) is inside ``polygon``, else minimum edge distance."""
    if point_in_polygon_2d(x, y, polygon):
        return 0.0
    n = len(polygon)
    if n == 0:
        return float("inf")
    best = float("inf")
    for i in range(n):
        x1, y1 = polygon[i]
        x2, y2 = polygon[(i + 1) % n]
        d = point_to_segment_distance_2d(x, y, x1, y1, x2, y2)
        if d < best:
            best = d
    return best


def _as_finite_float(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    v = float(value)
    if not math.isfinite(v):
        raise ValueError(f"{field} must be finite")
    return v


def _as_positive_float(value: Any, field: str) -> float:
    v = _as_finite_float(value, field)
    if v <= 0.0:
        raise ValueError(f"{field} must be > 0")
    return v


def _as_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be an integer")
    return int(value)


def _orient_2d(
    p: Tuple[float, float],
    q: Tuple[float, float],
    r: Tuple[float, float],
) -> float:
    return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])


def _on_segment_2d(
    p: Tuple[float, float],
    q: Tuple[float, float],
    r: Tuple[float, float],
    eps: float = 1e-12,
) -> bool:
    return (
        min(p[0], r[0]) - eps <= q[0] <= max(p[0], r[0]) + eps
        and min(p[1], r[1]) - eps <= q[1] <= max(p[1], r[1]) + eps
    )


def _segments_intersect_2d(
    a1: Tuple[float, float],
    a2: Tuple[float, float],
    b1: Tuple[float, float],
    b2: Tuple[float, float],
    eps: float = 1e-12,
) -> bool:
    """Return True if closed 2D segments [a1, a2] and [b1, b2] intersect."""
    if (
        max(a1[0], a2[0]) + eps < min(b1[0], b2[0])
        or max(b1[0], b2[0]) + eps < min(a1[0], a2[0])
        or max(a1[1], a2[1]) + eps < min(b1[1], b2[1])
        or max(b1[1], b2[1]) + eps < min(a1[1], a2[1])
    ):
        return False
    o1 = _orient_2d(a1, a2, b1)
    o2 = _orient_2d(a1, a2, b2)
    o3 = _orient_2d(b1, b2, a1)
    o4 = _orient_2d(b1, b2, a2)
    if not (
        math.isfinite(o1)
        and math.isfinite(o2)
        and math.isfinite(o3)
        and math.isfinite(o4)
    ):
        raise ValueError("polygon edge orientation overflow")
    if ((o1 > eps and o2 < -eps) or (o1 < -eps and o2 > eps)) and (
        (o3 > eps and o4 < -eps) or (o3 < -eps and o4 > eps)
    ):
        return True
    if abs(o1) <= eps and _on_segment_2d(a1, b1, a2, eps):
        return True
    if abs(o2) <= eps and _on_segment_2d(a1, b2, a2, eps):
        return True
    if abs(o3) <= eps and _on_segment_2d(b1, a1, b2, eps):
        return True
    if abs(o4) <= eps and _on_segment_2d(b1, a2, b2, eps):
        return True
    return False


def _polygon_has_self_intersection(polygon: Sequence[Tuple[float, float]]) -> bool:
    """Return True if any two non-adjacent edges of a 2D polygon intersect."""
    n = len(polygon)
    if n < 4:
        return False
    for i in range(n):
        a1 = polygon[i]
        a2 = polygon[(i + 1) % n]
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue
            b1 = polygon[j]
            b2 = polygon[(j + 1) % n]
            if _segments_intersect_2d(a1, a2, b1, b2):
                return True
    return False


def _validate_polygon_2d(
    polygon: Any,
    field: str,
) -> Tuple[Tuple[float, float], ...]:
    if (
        not isinstance(polygon, Sequence)
        or isinstance(polygon, (str, bytes))
        or len(polygon) < 3
    ):
        raise ValueError(f"{field} must be a sequence of at least 3 vertices")
    pts: List[Tuple[float, float]] = []
    for idx, pt in enumerate(polygon):
        if (
            not isinstance(pt, Sequence)
            or isinstance(pt, (str, bytes))
            or len(pt) != 2
        ):
            raise ValueError(f"{field}[{idx}] must be a 2-element coordinate pair")
        px = _as_finite_float(pt[0], f"{field}[{idx}][0]")
        py = _as_finite_float(pt[1], f"{field}[{idx}][1]")
        pts.append((px, py))
    return tuple(pts)


@dataclasses.dataclass(frozen=True)
class Point3D:
    """3D coordinate in meters."""

    x: float
    y: float
    z: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "x", _as_finite_float(self.x, "Point3D.x"))
        object.__setattr__(self, "y", _as_finite_float(self.y, "Point3D.y"))
        object.__setattr__(self, "z", _as_finite_float(self.z, "Point3D.z"))

    def to_dict(self) -> Dict[str, float]:
        return {"x": round(self.x, 4), "y": round(self.y, 4), "z": round(self.z, 4)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Point3D":
        if not isinstance(data, Mapping):
            raise ValueError("Point3D must be a mapping")
        coords: Dict[str, float] = {}
        for axis in ("x", "y", "z"):
            if axis not in data:
                raise ValueError(f"Point3D missing '{axis}'")
            coords[axis] = _as_finite_float(data[axis], f"Point3D.{axis}")
        return cls(x=coords["x"], y=coords["y"], z=coords["z"])


@dataclasses.dataclass(frozen=True)
class APAnchor:
    """Optional known Wi-Fi Access Point 3D position for Fresnel intersection."""

    bssid: str
    position: Point3D
    freq_mhz: float = 2437.0
    label: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.bssid, str) or not self.bssid.strip():
            raise ValueError("APAnchor.bssid must be a non-empty string")
        if not isinstance(self.position, Point3D):
            raise ValueError("APAnchor.position must be a Point3D")
        object.__setattr__(
            self, "freq_mhz", _as_positive_float(self.freq_mhz, "APAnchor.freq_mhz")
        )
        if not isinstance(self.label, str):
            raise ValueError("APAnchor.label must be a string")

    @property
    def wavelength_m(self) -> float:
        freq_hz = max(1e6, float(self.freq_mhz) * 1e6)
        return SPEED_OF_LIGHT_MPS / freq_hz

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bssid": self.bssid.lower(),
            "x": round(self.position.x, 4),
            "y": round(self.position.y, 4),
            "z": round(self.position.z, 4),
            "freq_mhz": float(self.freq_mhz),
            "label": self.label,
        }

    @classmethod
    def from_dict(cls, bssid: str, data: Mapping[str, Any]) -> "APAnchor":
        if not isinstance(bssid, str) or not bssid.strip():
            raise ValueError("APAnchor bssid must be a non-empty string")
        if not isinstance(data, Mapping):
            raise ValueError("APAnchor entry must be a mapping")
        position = Point3D.from_dict(data)
        raw_freq = data.get("freq_mhz", 2437.0)
        freq_mhz = _as_positive_float(raw_freq, "APAnchor.freq_mhz")
        raw_label = data.get("label", "")
        if not isinstance(raw_label, str):
            raise ValueError("APAnchor.label must be a string")
        return cls(
            bssid=bssid.strip().lower(),
            position=position,
            freq_mhz=freq_mhz,
            label=raw_label,
        )


@dataclasses.dataclass(frozen=True)
class RoomVolume:
    """Extruded 3D room volume derived from a 2D floorplan polygon."""

    room_id: str
    name: str
    polygon_plan: Tuple[Tuple[float, float], ...]
    polygon_m: Tuple[Tuple[float, float], ...]
    z_min_m: float
    z_max_m: float

    def __post_init__(self) -> None:
        if not isinstance(self.room_id, str) or not self.room_id.strip():
            raise ValueError("RoomVolume.room_id must be a non-empty string")
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("RoomVolume.name must be a non-empty string")
        z_min = _as_finite_float(self.z_min_m, "RoomVolume.z_min_m")
        z_max = _as_finite_float(self.z_max_m, "RoomVolume.z_max_m")
        if not (z_min < z_max) or not math.isfinite(z_max - z_min):
            raise ValueError("RoomVolume requires finite z_min_m < z_max_m")
        object.__setattr__(self, "z_min_m", z_min)
        object.__setattr__(self, "z_max_m", z_max)

        poly_plan = _validate_polygon_2d(
            self.polygon_plan, f"RoomVolume({self.room_id}).polygon_plan"
        )
        poly_m = _validate_polygon_2d(
            self.polygon_m, f"RoomVolume({self.room_id}).polygon_m"
        )
        object.__setattr__(self, "polygon_plan", poly_plan)
        object.__setattr__(self, "polygon_m", poly_m)

        area = self.area_m2
        if not math.isfinite(area) or area <= 1e-12:
            raise ValueError(
                f"RoomVolume '{self.room_id}' must have positive finite area_m2"
            )
        volume = self.volume_m3
        if not math.isfinite(volume) or volume <= 0.0:
            raise ValueError(
                f"RoomVolume '{self.room_id}' must have positive finite volume_m3"
            )
        # Validate centroid_m finiteness (Point3D.__post_init__ checks x, y, z)
        _ = self.centroid_m
        if _polygon_has_self_intersection(self.polygon_m):
            raise ValueError(
                f"RoomVolume '{self.room_id}' polygon must not self-intersect"
            )

    @property
    def area_m2(self) -> float:
        return polygon_area_2d(self.polygon_m)

    @property
    def height_m(self) -> float:
        return max(0.0, self.z_max_m - self.z_min_m)

    @property
    def volume_m3(self) -> float:
        return self.area_m2 * self.height_m

    @property
    def centroid_m(self) -> Point3D:
        cx, cy = polygon_centroid_2d(self.polygon_m)
        return Point3D(x=cx, y=cy, z=(self.z_min_m + self.z_max_m) * 0.5)

    @property
    def bounding_box_3d(self) -> Dict[str, float]:
        xs = [p[0] for p in self.polygon_m]
        ys = [p[1] for p in self.polygon_m]
        return {
            "x_min_m": round(min(xs), 4),
            "x_max_m": round(max(xs), 4),
            "y_min_m": round(min(ys), 4),
            "y_max_m": round(max(ys), 4),
            "z_min_m": round(self.z_min_m, 4),
            "z_max_m": round(self.z_max_m, 4),
        }

    def contains_point(self, pt: Point3D) -> bool:
        if not (self.z_min_m <= pt.z <= self.z_max_m):
            return False
        return point_in_polygon_2d(pt.x, pt.y, self.polygon_m)

    def distance_to_point_3d(self, pt: Point3D) -> float:
        d_xy = distance_to_polygon_2d(pt.x, pt.y, self.polygon_m)
        if pt.z < self.z_min_m:
            d_z = self.z_min_m - pt.z
        elif pt.z > self.z_max_m:
            d_z = pt.z - self.z_max_m
        else:
            d_z = 0.0
        return math.hypot(d_xy, d_z)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.room_id,
            "name": self.name,
            "p": [[p[0], p[1]] for p in self.polygon_plan],
            "area_m2": round(self.area_m2, 4),
            "volume_m3": round(self.volume_m3, 4),
            "centroid_m": self.centroid_m.to_dict(),
            "bounding_box_3d": self.bounding_box_3d,
        }


def fresnel_radius_m(
    d1_m: float,
    d2_m: float,
    wavelength_m: float,
    zone_order: int = DEFAULT_FRESNEL_ZONE_ORDER,
) -> float:
    """Compute n-th Fresnel zone radius (meters) at distances d1, d2 along link."""
    total = d1_m + d2_m
    if total <= 1e-9 or d1_m <= 0.0 or d2_m <= 0.0 or wavelength_m <= 0.0:
        return 0.0
    return math.sqrt(max(0.0, float(zone_order) * wavelength_m * d1_m * d2_m / total))


def fresnel_room_intersection_score(
    room: RoomVolume,
    tablet: Point3D,
    ap: APAnchor,
    *,
    num_samples: int = DEFAULT_FRESNEL_SAMPLES,
    zone_order: int = DEFAULT_FRESNEL_ZONE_ORDER,
) -> float:
    """Compute [0.0, 1.0] fraction of a 3D Fresnel ellipsoid intersecting ``room``.

    Samples ``num_samples`` interior points along the 3D segment from
    ``tablet`` to ``ap.position`` and weights each sample by its overlap with
    the extruded room volume within the n-th Fresnel radius.
    """
    n = max(4, int(num_samples))
    dx = ap.position.x - tablet.x
    dy = ap.position.y - tablet.y
    dz = ap.position.z - tablet.z
    link_len = math.sqrt(dx * dx + dy * dy + dz * dz)
    if not (
        math.isfinite(dx)
        and math.isfinite(dy)
        and math.isfinite(dz)
        and math.isfinite(link_len)
    ):
        raise ValueError("Fresnel link length must be finite")
    if link_len <= 1e-9:
        return 1.0 if room.contains_point(tablet) else 0.0

    lam = ap.wavelength_m
    if not math.isfinite(lam) or lam <= 0.0:
        raise ValueError("Fresnel wavelength must be positive and finite")
    weighted_hits = 0.0
    total_weight = 0.0

    for idx in range(1, n + 1):
        t = idx / (n + 1.0)
        pt = Point3D(
            x=tablet.x + dx * t,
            y=tablet.y + dy * t,
            z=tablet.z + dz * t,
        )
        d1 = link_len * t
        d2 = link_len * (1.0 - t)
        r_f = fresnel_radius_m(d1, d2, lam, zone_order=zone_order)
        if not math.isfinite(r_f):
            raise ValueError("Fresnel radius must be finite")
        # Weight central Fresnel region proportionally to its cross-sectional radius
        w = max(0.05, r_f)
        total_weight += w

        dist = room.distance_to_point_3d(pt)
        if not math.isfinite(dist):
            raise ValueError("Fresnel sample distance must be finite")
        if dist <= 1e-9:
            weighted_hits += w
        elif r_f > 1e-9 and dist < r_f:
            # Partial Fresnel ellipsoid penetration into the room volume
            overlap = max(0.0, 1.0 - (dist / r_f))
            weighted_hits += w * overlap

    if total_weight <= 1e-12:
        return 0.0
    return round(min(1.0, max(0.0, weighted_hits / total_weight)), 4)


@dataclasses.dataclass
class FloorplanConfig:
    """Offline 3D apartment floorplan configuration."""

    name: str
    plan_rev: int
    grid: int
    units_per_meter: float
    ceiling_z_m: float
    tablet_anchor: Point3D
    rooms: Tuple[RoomVolume, ...]
    ap_anchors: Dict[str, APAnchor] = dataclasses.field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("FloorplanConfig.name must be a non-empty string")
        self.plan_rev = _as_int(self.plan_rev, "plan_rev")
        self.grid = _as_int(self.grid, "grid")
        if self.grid <= 0:
            raise ValueError("grid must be > 0")
        self.units_per_meter = _as_positive_float(
            self.units_per_meter, "units_per_meter"
        )
        self.ceiling_z_m = _as_positive_float(self.ceiling_z_m, "ceiling_z_m")
        if not isinstance(self.tablet_anchor, Point3D):
            raise ValueError("tablet_anchor must be a Point3D")
        if (
            not isinstance(self.rooms, Sequence)
            or isinstance(self.rooms, (str, bytes))
            or not self.rooms
        ):
            raise ValueError("rooms must be a non-empty sequence of RoomVolume")
        seen_ids: set[str] = set()
        validated_rooms: List[RoomVolume] = []
        for idx, room in enumerate(self.rooms):
            if not isinstance(room, RoomVolume):
                raise ValueError(f"rooms[{idx}] must be a RoomVolume")
            if room.room_id in seen_ids:
                raise ValueError(f"duplicate room id '{room.room_id}'")
            seen_ids.add(room.room_id)
            validated_rooms.append(room)
        self.rooms = tuple(validated_rooms)
        if not isinstance(self.ap_anchors, Mapping):
            raise ValueError("ap_anchors must be a mapping")
        validated_anchors: Dict[str, APAnchor] = {}
        for bssid, anchor in self.ap_anchors.items():
            if not isinstance(bssid, str) or not bssid.strip():
                raise ValueError("ap_anchors key must be a non-empty string")
            if not isinstance(anchor, APAnchor):
                raise ValueError(f"ap_anchors[{bssid!r}] must be an APAnchor")
            validated_anchors[bssid] = anchor
        self.ap_anchors = validated_anchors

    @property
    def room_ids(self) -> Tuple[str, ...]:
        return tuple(r.room_id for r in self.rooms)

    def get_room(self, room_id: str) -> Optional[RoomVolume]:
        for r in self.rooms:
            if r.room_id == room_id:
                return r
        return None

    def room_for_point(self, pt: Point3D) -> Optional[RoomVolume]:
        for r in self.rooms:
            if r.contains_point(pt):
                return r
        return None

    def compute_fresnel_matrix(
        self,
        *,
        num_samples: int = DEFAULT_FRESNEL_SAMPLES,
        zone_order: int = DEFAULT_FRESNEL_ZONE_ORDER,
    ) -> Dict[str, Dict[str, float]]:
        """Return ``{room_id: {bssid: intersection_score}}`` for configured APs."""
        matrix: Dict[str, Dict[str, float]] = {}
        for room in self.rooms:
            row: Dict[str, float] = {}
            for bssid, ap in sorted(self.ap_anchors.items()):
                row[bssid] = fresnel_room_intersection_score(
                    room,
                    self.tablet_anchor,
                    ap,
                    num_samples=num_samples,
                    zone_order=zone_order,
                )
            matrix[room.room_id] = row
        return matrix

    def to_dict(self) -> Dict[str, Any]:
        return {
            "meta": {
                "name": self.name,
                "grid": self.grid,
                "planRev": self.plan_rev,
                "units_per_meter": self.units_per_meter,
                "ceiling_z_m": self.ceiling_z_m,
            },
            "tablet_anchor": self.tablet_anchor.to_dict(),
            "rooms": [r.to_dict() for r in self.rooms],
            "ap_anchors": {
                bssid: ap.to_dict() for bssid, ap in sorted(self.ap_anchors.items())
            },
        }

    @classmethod
    def default(
        cls,
        *,
        ceiling_z_m: float = DEFAULT_CEILING_Z_M,
        units_per_meter: float = DEFAULT_UNITS_PER_METER,
        tablet_anchor: Optional[Tuple[float, float, float]] = None,
        ap_anchors: Optional[Mapping[str, APAnchor]] = None,
    ) -> "FloorplanConfig":
        """Build the default 8-room apartment config matching ``deck/amap_es56.js``."""
        validated_units = _as_positive_float(units_per_meter, "units_per_meter")
        validated_ceiling = _as_positive_float(ceiling_z_m, "ceiling_z_m")
        if tablet_anchor is None:
            tx, ty, tz = DEFAULT_TABLET_ANCHOR_M
        else:
            if (
                not isinstance(tablet_anchor, Sequence)
                or isinstance(tablet_anchor, (str, bytes))
                or len(tablet_anchor) != 3
            ):
                raise ValueError(
                    "tablet_anchor must be a 3-element coordinate sequence"
                )
            tx = _as_finite_float(tablet_anchor[0], "tablet_anchor[0]")
            ty = _as_finite_float(tablet_anchor[1], "tablet_anchor[1]")
            tz = _as_finite_float(tablet_anchor[2], "tablet_anchor[2]")

        volumes: List[RoomVolume] = []
        for raw in DEFAULT_AMAP_ROOMS:
            poly_plan = tuple((float(pt[0]), float(pt[1])) for pt in raw["p"])
            poly_m = tuple(
                (pt[0] / validated_units, pt[1] / validated_units)
                for pt in poly_plan
            )
            volumes.append(
                RoomVolume(
                    room_id=str(raw["id"]),
                    name=str(raw["name"]),
                    polygon_plan=poly_plan,
                    polygon_m=poly_m,
                    z_min_m=0.0,
                    z_max_m=validated_ceiling,
                )
            )
        anchors: Dict[str, APAnchor] = {}
        if ap_anchors is not None:
            if not isinstance(ap_anchors, Mapping):
                raise ValueError("ap_anchors must be a mapping")
            for k, v in ap_anchors.items():
                if not isinstance(k, str) or not k.strip():
                    raise ValueError("ap_anchors key must be a non-empty string")
                if not isinstance(v, APAnchor):
                    raise ValueError(f"ap_anchors[{k!r}] must be an APAnchor")
                anchors[k.strip().lower()] = v
        return cls(
            name="Apartment",
            plan_rev=DEFAULT_PLAN_REV,
            grid=DEFAULT_GRID,
            units_per_meter=validated_units,
            ceiling_z_m=validated_ceiling,
            tablet_anchor=Point3D(x=tx, y=ty, z=tz),
            rooms=tuple(volumes),
            ap_anchors=anchors,
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "FloorplanConfig":
        if not isinstance(data, Mapping):
            raise ValueError("floorplan must be a mapping")

        if "meta" in data:
            raw_meta = data["meta"]
            if not isinstance(raw_meta, Mapping):
                raise ValueError("floorplan.meta must be a mapping")
            meta: Mapping[str, Any] = raw_meta
        else:
            meta = {}

        units_per_meter = _as_positive_float(
            meta.get("units_per_meter", DEFAULT_UNITS_PER_METER),
            "meta.units_per_meter",
        )
        ceiling_z_m = _as_positive_float(
            meta.get("ceiling_z_m", DEFAULT_CEILING_Z_M),
            "meta.ceiling_z_m",
        )
        raw_name = meta.get("name", "Apartment")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError("meta.name must be a non-empty string")
        plan_rev = _as_int(meta.get("planRev", DEFAULT_PLAN_REV), "meta.planRev")
        grid = _as_int(meta.get("grid", DEFAULT_GRID), "meta.grid")
        if grid <= 0:
            raise ValueError("meta.grid must be > 0")

        if "tablet_anchor" in data:
            raw_tablet = data["tablet_anchor"]
            if not isinstance(raw_tablet, Mapping):
                raise ValueError("floorplan.tablet_anchor must be a mapping")
            tablet = Point3D.from_dict(raw_tablet)
        else:
            tablet = Point3D(*DEFAULT_TABLET_ANCHOR_M)

        if "rooms" in data:
            raw_rooms = data["rooms"]
            if (
                not isinstance(raw_rooms, Sequence)
                or isinstance(raw_rooms, (str, bytes))
                or not raw_rooms
            ):
                raise ValueError("floorplan.rooms must be a non-empty list")
        else:
            raw_rooms = DEFAULT_AMAP_ROOMS

        volumes: List[RoomVolume] = []
        seen_room_ids: set[str] = set()
        for idx, raw in enumerate(raw_rooms):
            if not isinstance(raw, Mapping):
                raise ValueError(f"floorplan.rooms[{idx}] must be a mapping")
            room_id = raw.get("id")
            if not isinstance(room_id, str) or not room_id.strip():
                raise ValueError(f"floorplan.rooms[{idx}].id must be a non-empty string")
            if room_id in seen_room_ids:
                raise ValueError(f"duplicate room id '{room_id}'")
            seen_room_ids.add(room_id)
            room_name = raw.get("name")
            if not isinstance(room_name, str) or not room_name.strip():
                raise ValueError(
                    f"floorplan.rooms[{idx}].name must be a non-empty string"
                )
            raw_poly = raw.get("p")
            if (
                not isinstance(raw_poly, Sequence)
                or isinstance(raw_poly, (str, bytes))
                or len(raw_poly) < 3
            ):
                raise ValueError(
                    f"floorplan.rooms[{idx}].p must be a list of at least 3 vertices"
                )
            poly_pts: List[Tuple[float, float]] = []
            for v_idx, pt in enumerate(raw_poly):
                if (
                    not isinstance(pt, Sequence)
                    or isinstance(pt, (str, bytes))
                    or len(pt) != 2
                ):
                    raise ValueError(
                        f"floorplan.rooms[{idx}].p[{v_idx}] must be a 2-element coordinate pair"
                    )
                px = _as_finite_float(pt[0], f"floorplan.rooms[{idx}].p[{v_idx}][0]")
                py = _as_finite_float(pt[1], f"floorplan.rooms[{idx}].p[{v_idx}][1]")
                poly_pts.append((px, py))
            poly_plan = tuple(poly_pts)
            poly_m = tuple(
                (pt[0] / units_per_meter, pt[1] / units_per_meter)
                for pt in poly_plan
            )
            if not all(
                math.isfinite(pt[0]) and math.isfinite(pt[1]) for pt in poly_m
            ):
                raise ValueError(f"floorplan.rooms[{idx}].p scaled coordinates overflow")
            volumes.append(
                RoomVolume(
                    room_id=room_id,
                    name=room_name,
                    polygon_plan=poly_plan,
                    polygon_m=poly_m,
                    z_min_m=0.0,
                    z_max_m=ceiling_z_m,
                )
            )

        ap_anchors: Dict[str, APAnchor] = {}
        if "ap_anchors" in data:
            raw_aps = data["ap_anchors"]
            if not isinstance(raw_aps, Mapping):
                raise ValueError("floorplan.ap_anchors must be a mapping")
            for bssid, ap_data in raw_aps.items():
                if not isinstance(bssid, str) or not bssid.strip():
                    raise ValueError("floorplan.ap_anchors key must be a non-empty string")
                if not isinstance(ap_data, Mapping):
                    raise ValueError(
                        f"floorplan.ap_anchors[{bssid!r}] must be a mapping"
                    )
                ap_anchors[bssid.strip().lower()] = APAnchor.from_dict(
                    bssid, ap_data
                )

        return cls(
            name=raw_name,
            plan_rev=plan_rev,
            grid=grid,
            units_per_meter=units_per_meter,
            ceiling_z_m=ceiling_z_m,
            tablet_anchor=tablet,
            rooms=tuple(volumes),
            ap_anchors=ap_anchors,
        )


def load_floorplan(path: Optional[Union[str, Path]] = None) -> FloorplanConfig:
    """Load a floorplan JSON config if ``path`` exists, else return default."""
    if path is None:
        return FloorplanConfig.default()
    target = Path(path)
    if not target.is_file():
        return FloorplanConfig.default()
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Floorplan config must be a JSON object: {target}")
    return FloorplanConfig.from_dict(raw)
