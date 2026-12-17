"""Room-level Wi-Fi RSSI fingerprinting engine for Ghost Deck.

Reads live Wi-Fi observations from rf.db strictly in read-only SQLite URI mode
(mode=ro) and stores room polygons, optional physical scale, and timestamped
RSSI fingerprints in an isolated deck/lab/spatial_lab.db SQLite database.

Operating rules:
- ZERO-MOCK: Never invent coordinates or room matches. Return explicit
  STANDBY_UNCALIBRATED when fewer than 2 rooms are calibrated, or
  STANDBY_NO_SIGNAL when 0 live BSSIDs are available or overlap.
- OFFLINE-FIRST: Pure Python stdlib + SQLite; zero network calls.
- SELF-HEALING: Auto-initializes spatial_lab.db and default rooms on first use.
"""

import json
import math
import os
import sqlite3
import time
from urllib.parse import quote

LAB_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LAB_DB = os.path.join(LAB_DIR, "spatial_lab.db")
DEFAULT_RF_DB = "/root/deck/rf.db"
MIN_CALIBRATED_ROOMS = 2
DEFAULT_GRID_UNIT = 25
DEFAULT_PLAN_REV = 20261112

# Room polygons synchronized with DEFAULT.rooms in deck/amap_es56.js
DEFAULT_ROOMS = (
    {
        "id": "closet",
        "name": "Closet",
        "polygon": [[250, 0], [400, 0], [400, 200], [250, 200]],
    },
    {
        "id": "bathroom",
        "name": "Bathroom",
        "polygon": [[400, 0], [700, 0], [700, 250], [400, 250]],
    },
    {
        "id": "kitchen",
        "name": "Kitchen",
        "polygon": [[700, 0], [1000, 0], [1000, 250], [700, 250]],
    },
    {
        "id": "dining_room",
        "name": "Dining Room",
        "polygon": [[1000, 0], [1350, 0], [1350, 400], [1000, 400]],
    },
    {
        "id": "hallway",
        "name": "Hallway",
        "polygon": [[400, 250], [1000, 250], [1000, 400], [400, 400]],
    },
    {
        "id": "bedroom",
        "name": "Bedroom",
        "polygon": [[250, 200], [400, 200], [400, 400], [700, 400], [700, 800], [250, 800]],
    },
    {
        "id": "living_room",
        "name": "Living Room",
        "polygon": [[700, 400], [1350, 400], [1350, 800], [700, 800]],
    },
    {
        "id": "patio",
        "name": "Enclosed Patio",
        "polygon": [[0, 350], [250, 350], [250, 800], [0, 800]],
    },
)


def _normalize_bssid(bssid):
    if not bssid:
        return ""
    return str(bssid).strip().upper()


def _parse_optional_scale(raw):
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("meters_per_grid_unit must be a positive number") from exc
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError("meters_per_grid_unit must be a positive finite number")
    return val


class SpatialLabEngine:
    """Isolated room-level Wi-Fi RSSI fingerprinting store and weighted k-NN classifier."""

    def __init__(self, lab_db_path=None, rf_db_path=None, max_age_s=120.0, k=3):
        self.lab_db_path = lab_db_path or DEFAULT_LAB_DB
        self.rf_db_path = rf_db_path or DEFAULT_RF_DB
        self.max_age_s = max_age_s
        self.k = max(1, int(k))

    def _connect_lab(self):
        parent = os.path.dirname(os.path.abspath(self.lab_db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.lab_db_path, timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def ensure_initialized(self):
        """Create spatial_lab.db tables and seed default room polygons if absent."""
        conn = self._connect_lab()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );
                CREATE TABLE IF NOT EXISTS rooms (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    polygon_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS fingerprints (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL,
                    ts REAL NOT NULL,
                    bssid_count INTEGER NOT NULL,
                    FOREIGN KEY(room_id) REFERENCES rooms(id)
                );
                CREATE TABLE IF NOT EXISTS fingerprint_samples (
                    fingerprint_id INTEGER NOT NULL,
                    bssid TEXT NOT NULL,
                    ssid TEXT,
                    rssi INTEGER NOT NULL,
                    mhz INTEGER,
                    PRIMARY KEY(fingerprint_id, bssid),
                    FOREIGN KEY(fingerprint_id) REFERENCES fingerprints(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_fingerprints_room_ts
                    ON fingerprints(room_id, ts DESC);
                CREATE INDEX IF NOT EXISTS idx_fp_samples_fp
                    ON fingerprint_samples(fingerprint_id);
                """
            )
            conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)",
                ("grid_unit", str(DEFAULT_GRID_UNIT)),
            )
            conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)",
                ("plan_rev", str(DEFAULT_PLAN_REV)),
            )
            for room in DEFAULT_ROOMS:
                conn.execute(
                    "INSERT OR IGNORE INTO rooms(id, name, polygon_json) VALUES (?, ?, ?)",
                    (room["id"], room["name"], json.dumps(room["polygon"])),
                )
            conn.commit()
        finally:
            conn.close()

    def _read_live_wifi(self, now=None):
        """Read live Wi-Fi rows from rf.db in read-only SQLite URI mode (mode=ro)."""
        if not self.rf_db_path or not os.path.exists(self.rf_db_path):
            return {}
        now_ts = time.time() if now is None else float(now)
        uri = "file:%s?mode=ro" % quote(os.path.abspath(self.rf_db_path), safe="/:")
        conn = None
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            cur = conn.execute(
                "SELECT bssid, ssid, rssi, mhz, last FROM wifi "
                "WHERE bssid IS NOT NULL AND rssi IS NOT NULL"
            )
            live = {}
            for bssid, ssid, rssi, mhz, last_ts in cur.fetchall():
                norm = _normalize_bssid(bssid)
                if not norm:
                    continue
                if self.max_age_s is not None and last_ts is not None:
                    try:
                        if now_ts - float(last_ts) > float(self.max_age_s):
                            continue
                    except (TypeError, ValueError):
                        continue
                try:
                    rssi_int = int(rssi)
                except (TypeError, ValueError):
                    continue
                mhz_int = None
                if mhz is not None:
                    try:
                        mhz_int = int(mhz)
                    except (TypeError, ValueError):
                        mhz_int = None
                live[norm] = {
                    "bssid": norm,
                    "ssid": ssid or "",
                    "rssi": rssi_int,
                    "mhz": mhz_int,
                    "last": float(last_ts) if last_ts is not None else None,
                }
            return live
        except sqlite3.Error:
            return {}
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    def _load_rooms_and_meta(self, conn):
        meta = {}
        for k, v in conn.execute("SELECT key, value FROM meta").fetchall():
            meta[k] = v
        rooms = []
        room_map = {}
        for rid, name, poly_json in conn.execute(
            "SELECT id, name, polygon_json FROM rooms ORDER BY rowid ASC"
        ).fetchall():
            try:
                poly = json.loads(poly_json)
            except (TypeError, ValueError):
                poly = []
            entry = {"id": rid, "name": name, "polygon": poly}
            rooms.append(entry)
            room_map[rid] = entry
        return rooms, room_map, meta

    def _load_fingerprints(self, conn):
        fps = []
        fp_rows = conn.execute(
            "SELECT id, room_id, ts FROM fingerprints ORDER BY id ASC"
        ).fetchall()
        if not fp_rows:
            return fps
        samples_by_fp = {}
        for fp_id, bssid, rssi in conn.execute(
            "SELECT fingerprint_id, bssid, rssi FROM fingerprint_samples"
        ).fetchall():
            norm = _normalize_bssid(bssid)
            if not norm:
                continue
            samples_by_fp.setdefault(fp_id, {})[norm] = int(rssi)
        for fp_id, room_id, ts in fp_rows:
            bssids = samples_by_fp.get(fp_id)
            if bssids:
                fps.append(
                    {
                        "id": int(fp_id),
                        "room_id": room_id,
                        "ts": float(ts),
                        "bssids": bssids,
                    }
                )
        return fps

    def calibrate_room(self, room_id, meters_per_grid_unit=None, now=None):
        """Record a timestamped room fingerprint from the latest live rf.db Wi-Fi rows."""
        self.ensure_initialized()
        rid = str(room_id or "").strip()
        if not rid:
            raise ValueError("room_id is required")
        scale_val = None
        if meters_per_grid_unit is not None:
            scale_val = _parse_optional_scale(meters_per_grid_unit)

        conn = self._connect_lab()
        try:
            exists = conn.execute(
                "SELECT id, name FROM rooms WHERE id = ?", (rid,)
            ).fetchone()
            if not exists:
                raise ValueError(f"unknown room_id: {rid}")
            if scale_val is not None:
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES ('meters_per_grid_unit', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (str(scale_val),),
                )
                conn.commit()
        finally:
            conn.close()

        now_ts = time.time() if now is None else float(now)
        live = self._read_live_wifi(now=now_ts)
        if not live:
            return {
                "ok": False,
                "status": "STANDBY_NO_SIGNAL",
                "err": "no live wifi observations in rf.db",
                "room_id": rid,
                "bssid_count": 0,
                "ts": round(now_ts, 3),
            }

        conn = self._connect_lab()
        try:
            cur = conn.execute(
                "INSERT INTO fingerprints(room_id, ts, bssid_count) VALUES (?, ?, ?)",
                (rid, now_ts, len(live)),
            )
            fp_id = cur.lastrowid
            conn.executemany(
                "INSERT INTO fingerprint_samples(fingerprint_id, bssid, ssid, rssi, mhz) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (fp_id, b["bssid"], b["ssid"], b["rssi"], b["mhz"])
                    for b in sorted(live.values(), key=lambda x: x["bssid"])
                ],
            )
            conn.commit()
        finally:
            conn.close()

        return {
            "ok": True,
            "room_id": rid,
            "fingerprint_id": int(fp_id),
            "bssid_count": len(live),
            "ts": round(now_ts, 3),
            "spatial": self.get_spatial_state(now=now_ts),
        }

    def get_spatial_state(self, now=None):
        """Compute current room-level RF occupancy state using weighted k-NN over overlapping BSSIDs."""
        self.ensure_initialized()
        now_ts = time.time() if now is None else float(now)

        conn = self._connect_lab()
        try:
            rooms, room_map, meta = self._load_rooms_and_meta(conn)
            fps = self._load_fingerprints(conn)
        finally:
            conn.close()

        samples_per_room = {r["id"]: 0 for r in rooms}
        last_cal_per_room = {}
        for fp in fps:
            rid = fp["room_id"]
            if rid in samples_per_room:
                samples_per_room[rid] += 1
                prev = last_cal_per_room.get(rid, 0.0)
                if fp["ts"] > prev:
                    last_cal_per_room[rid] = fp["ts"]

        calibrated_room_ids = sorted(
            rid for rid, cnt in samples_per_room.items() if cnt > 0
        )
        calibrated_count = len(calibrated_room_ids)

        scale_raw = meta.get("meters_per_grid_unit")
        meters_per_grid_unit = None
        if scale_raw not in (None, ""):
            try:
                meters_per_grid_unit = float(scale_raw)
            except (TypeError, ValueError):
                meters_per_grid_unit = None

        live = self._read_live_wifi(now=now_ts)
        live_bssids = set(live.keys())

        def _build_rooms_payload(scores=None, overlaps=None, rmsds=None):
            scores = scores or {}
            overlaps = overlaps or {}
            rmsds = rmsds or {}
            out = []
            for r in rooms:
                rid = r["id"]
                cnt = samples_per_room.get(rid, 0)
                out.append(
                    {
                        "id": rid,
                        "name": r["name"],
                        "polygon": r["polygon"],
                        "samples": cnt,
                        "calibrated": cnt > 0,
                        "last_calibrated": (
                            round(last_cal_per_room[rid], 3)
                            if rid in last_cal_per_room
                            else None
                        ),
                        "score": round(float(scores.get(rid, 0.0)), 4),
                        "overlap_bssids": int(overlaps.get(rid, 0)),
                        "avg_rmsd": (
                            round(float(rmsds[rid]), 3)
                            if rid in rmsds and rmsds[rid] is not None
                            else None
                        ),
                    }
                )
            return out

        base = {
            "ok": True,
            "matched_room": None,
            "matched_room_name": None,
            "confidence": 0.0,
            "matched_bssids": 0,
            "live_bssids": len(live_bssids),
            "calibrated_rooms": calibrated_count,
            "total_rooms": len(rooms),
            "min_calibrated_rooms": MIN_CALIBRATED_ROOMS,
            "meters_per_grid_unit": meters_per_grid_unit,
            "grid_unit": int(meta.get("grid_unit") or DEFAULT_GRID_UNIT),
            "ts": round(now_ts, 3),
        }

        if calibrated_count < MIN_CALIBRATED_ROOMS:
            base["status"] = "STANDBY_UNCALIBRATED"
            base["rooms"] = _build_rooms_payload()
            return base

        if not live_bssids:
            base["status"] = "STANDBY_NO_SIGNAL"
            base["rooms"] = _build_rooms_payload()
            return base

        # Score each stored fingerprint against live scan over overlapping BSSIDs
        neighbors = []
        for fp in fps:
            fp_bssids = fp["bssids"]
            overlap = live_bssids.intersection(fp_bssids.keys())
            if not overlap:
                continue
            sq_sum = 0.0
            for b in overlap:
                diff = float(live[b]["rssi"]) - float(fp_bssids[b])
                sq_sum += diff * diff
            rmsd = math.sqrt(sq_sum / len(overlap))
            union_count = len(live_bssids.union(fp_bssids.keys()))
            overlap_ratio = len(overlap) / float(max(1, union_count))
            # Lower effective distance = closer match; higher overlap ratio rewards stronger shared BSSID set
            eff_dist = (rmsd + 1.0) / overlap_ratio
            weight = overlap_ratio / (1.0 + rmsd)
            neighbors.append(
                {
                    "id": fp["id"],
                    "room_id": fp["room_id"],
                    "ts": fp["ts"],
                    "overlap": len(overlap),
                    "rmsd": rmsd,
                    "eff_dist": eff_dist,
                    "weight": weight,
                }
            )

        if not neighbors:
            base["status"] = "STANDBY_NO_SIGNAL"
            base["rooms"] = _build_rooms_payload()
            return base

        # Deterministic sort for weighted k-NN
        neighbors.sort(
            key=lambda n: (n["eff_dist"], n["rmsd"], -n["overlap"], -n["ts"], n["id"])
        )
        top_k = neighbors[: self.k]

        room_weights = {}
        room_overlap = {}
        room_rmsd_sum = {}
        room_hits = {}
        for n in top_k:
            rid = n["room_id"]
            room_weights[rid] = room_weights.get(rid, 0.0) + n["weight"]
            room_overlap[rid] = max(room_overlap.get(rid, 0), n["overlap"])
            room_rmsd_sum[rid] = room_rmsd_sum.get(rid, 0.0) + n["rmsd"]
            room_hits[rid] = room_hits.get(rid, 0) + 1

        total_weight = sum(room_weights.values())
        if total_weight <= 0.0:
            base["status"] = "STANDBY_NO_SIGNAL"
            base["rooms"] = _build_rooms_payload()
            return base

        scores = {rid: w / total_weight for rid, w in room_weights.items()}
        avg_rmsds = {
            rid: room_rmsd_sum[rid] / float(room_hits[rid]) for rid in room_hits
        }

        ranked = sorted(
            scores.keys(),
            key=lambda rid: (
                -scores[rid],
                -room_overlap.get(rid, 0),
                avg_rmsds.get(rid, 999.0),
                rid,
            ),
        )
        winner = ranked[0]

        base["status"] = "ACTIVE"
        base["matched_room"] = winner
        base["matched_room_name"] = room_map[winner]["name"] if winner in room_map else winner
        base["confidence"] = round(scores[winner], 4)
        base["matched_bssids"] = int(room_overlap.get(winner, 0))
        base["rooms"] = _build_rooms_payload(scores, room_overlap, avg_rmsds)
        return base
