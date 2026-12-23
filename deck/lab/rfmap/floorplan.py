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


@dataclasses.dataclass(frozen=True)
class Point3D:
    """3D coordinate in meters."""

    x: float
    y: float
    z: float

    def to_dict(self) -> Dict[str, float]:
        return {"x": round(self.x, 4), "y": round(self.y, 4), "z": round(self.z, 4)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Point3D":
        return cls(x=float(data["x"]), y=float(data["y"]), z=float(data["z"]))


@dataclasses.dataclass(frozen=True)
class APAnchor:
    """Optional known Wi-Fi Access Point 3D position for Fresnel intersection."""

    bssid: str
    position: Point3D
    freq_mhz: float = 2437.0
    label: str = ""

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
        return cls(
            bssid=bssid.strip().lower(),
            position=Point3D(
                x=float(data["x"]),
                y=float(data["y"]),
                z=float(data["z"]),
            ),
            freq_mhz=float(data.get("freq_mhz", 2437.0)),
            label=str(data.get("label", "")),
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
    if link_len <= 1e-9:
        return 1.0 if room.contains_point(tablet) else 0.0

    lam = ap.wavelength_m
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
        # Weight central Fresnel region proportionally to its cross-sectional radius
        w = max(0.05, r_f)
        total_weight += w

        dist = room.distance_to_point_3d(pt)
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
        if self.units_per_meter <= 0:
            raise ValueError("units_per_meter must be > 0")
        if self.ceiling_z_m <= 0:
            raise ValueError("ceiling_z_m must be > 0")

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

    def with_overrides(
        self,
        *,
        ceiling_z_m: Optional[float] = None,
        tablet_anchor: Optional[Union[Point3D, Tuple[float, float, float]]] = None,
        ap_anchors: Optional[Mapping[str, APAnchor]] = None,
        merge_ap_anchors: bool = True,
    ) -> "FloorplanConfig":
        """Return a new ``FloorplanConfig`` preserving metadata and custom rooms.

        Updates ``ceiling_z_m``, ``tablet_anchor``, and ``ap_anchors`` without
        mutating ``self``, and recomputes ``z_max_m`` on every preserved
        ``RoomVolume`` so 3D volumes and Fresnel weights stay consistent.
        """
        eff_z = float(ceiling_z_m) if ceiling_z_m is not None else self.ceiling_z_m
        if tablet_anchor is None:
            eff_tablet = self.tablet_anchor
        elif isinstance(tablet_anchor, Point3D):
            eff_tablet = tablet_anchor
        else:
            eff_tablet = Point3D(
                x=float(tablet_anchor[0]),
                y=float(tablet_anchor[1]),
                z=float(tablet_anchor[2]),
            )

        eff_aps: Dict[str, APAnchor] = (
            dict(self.ap_anchors) if merge_ap_anchors else {}
        )
        if ap_anchors is not None:
            for k, v in ap_anchors.items():
                eff_aps[k.strip().lower()] = v

        updated_rooms = tuple(
            dataclasses.replace(room, z_max_m=eff_z) for room in self.rooms
        )
        return FloorplanConfig(
            name=self.name,
            plan_rev=self.plan_rev,
            grid=self.grid,
            units_per_meter=self.units_per_meter,
            ceiling_z_m=eff_z,
            tablet_anchor=eff_tablet,
            rooms=updated_rooms,
            ap_anchors=eff_aps,
        )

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
        tx, ty, tz = tablet_anchor or DEFAULT_TABLET_ANCHOR_M
        volumes: List[RoomVolume] = []
        for raw in DEFAULT_AMAP_ROOMS:
            poly_plan = tuple((float(pt[0]), float(pt[1])) for pt in raw["p"])
            poly_m = tuple(
                (pt[0] / units_per_meter, pt[1] / units_per_meter)
                for pt in poly_plan
            )
            volumes.append(
                RoomVolume(
                    room_id=str(raw["id"]),
                    name=str(raw["name"]),
                    polygon_plan=poly_plan,
                    polygon_m=poly_m,
                    z_min_m=0.0,
                    z_max_m=float(ceiling_z_m),
                )
            )
        anchors = {
            k.strip().lower(): v for k, v in (ap_anchors or {}).items()
        }
        return cls(
            name="Apartment",
            plan_rev=DEFAULT_PLAN_REV,
            grid=DEFAULT_GRID,
            units_per_meter=float(units_per_meter),
            ceiling_z_m=float(ceiling_z_m),
            tablet_anchor=Point3D(x=float(tx), y=float(ty), z=float(tz)),
            rooms=tuple(volumes),
            ap_anchors=anchors,
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "FloorplanConfig":
        meta = data.get("meta") or {}
        units_per_meter = float(meta.get("units_per_meter", DEFAULT_UNITS_PER_METER))
        ceiling_z_m = float(meta.get("ceiling_z_m", DEFAULT_CEILING_Z_M))
        raw_tablet = data.get("tablet_anchor")
        if isinstance(raw_tablet, Mapping):
            tablet = Point3D.from_dict(raw_tablet)
        else:
            tablet = Point3D(*DEFAULT_TABLET_ANCHOR_M)

        raw_rooms = data.get("rooms") or DEFAULT_AMAP_ROOMS
        volumes: List[RoomVolume] = []
        for raw in raw_rooms:
            poly_plan = tuple((float(pt[0]), float(pt[1])) for pt in raw["p"])
            poly_m = tuple(
                (pt[0] / units_per_meter, pt[1] / units_per_meter)
                for pt in poly_plan
            )
            volumes.append(
                RoomVolume(
                    room_id=str(raw["id"]),
                    name=str(raw["name"]),
                    polygon_plan=poly_plan,
                    polygon_m=poly_m,
                    z_min_m=0.0,
                    z_max_m=ceiling_z_m,
                )
            )

        ap_anchors: Dict[str, APAnchor] = {}
        raw_aps = data.get("ap_anchors") or {}
        if isinstance(raw_aps, Mapping):
            for bssid, ap_data in raw_aps.items():
                if isinstance(ap_data, Mapping):
                    ap_anchors[bssid.strip().lower()] = APAnchor.from_dict(
                        bssid, ap_data
                    )

        return cls(
            name=str(meta.get("name", "Apartment")),
            plan_rev=int(meta.get("planRev", DEFAULT_PLAN_REV)),
            grid=int(meta.get("grid", DEFAULT_GRID)),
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
