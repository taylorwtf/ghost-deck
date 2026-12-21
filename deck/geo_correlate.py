#!/usr/bin/env python3
"""Read-only bounded-window GNSS-to-RF spatial-temporal correlation and GeoJSON streaming.

All database reads use explicit named columns and bounded cursor batching
(`cursor.fetchmany(batch_size)`) without calling `fetchall()`.
Never synthesizes or extrapolates coordinates when no valid GNSS fix exists
within `max_fix_age_s`.
"""

import contextlib
import heapq
import json
import math
import sqlite3

VALID_LAYERS = ("gnss", "wifi", "cells", "sib1", "events")
DEFAULT_LAYERS = ("gnss",)

DEFAULT_MAX_FIX_AGE_S = 30.0
MIN_MAX_FIX_AGE_S = 0.0
MAX_MAX_FIX_AGE_S = 3600.0

DEFAULT_CLOCK_SKEW_S = 0.0
MIN_CLOCK_SKEW_S = -300.0
MAX_CLOCK_SKEW_S = 300.0

DEFAULT_BATCH_ROWS = 500
MAX_NODE_ID_LEN = 128

_ALLOWLISTED_TABLES = frozenset(("gnss", "wifi", "cells", "sib1", "events", "rssi_hist"))
_GNSS_NAMED_COLS = ("ts", "lat", "lon", "alt", "sats", "cn0", "node_id")
_WIFI_NAMED_COLS = ("bssid", "ssid", "chan", "mhz", "rssi", "cipher", "vendor", "first", "last", "node_id")
_CELLS_NAMED_COLS = ("ts", "sim", "data", "node_id")
_SIB1_NAMED_COLS = ("ts", "pci", "earfcn", "data", "node_id")
_EVENTS_NAMED_COLS = ("ts", "src", "kind", "data", "node_id")

_GEOJSON_NOTE = "coordinates only from live GNSS fixes; empty until fix feed exists"


def validate_ts(raw):
    """Return finite float timestamp or None if invalid."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return val


def validate_gnss_coords(lat, lon):
    """Return (float_lat, float_lon) if both are finite numbers in WGS84 bounds, else None."""
    if lat is None or lon is None or isinstance(lat, bool) or isinstance(lon, bool):
        return None
    try:
        lat_f = float(lat)
        lon_f = float(lon)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lat_f) and math.isfinite(lon_f)):
        return None
    if lat_f < -90.0 or lat_f > 90.0 or lon_f < -180.0 or lon_f > 180.0:
        return None
    return (lat_f, lon_f)


def _parse_finite_float(raw, name):
    if raw is None or isinstance(raw, bool):
        raise ValueError("invalid %s" % name)
    s = str(raw).strip()
    if not s:
        raise ValueError("invalid %s" % name)
    try:
        val = float(s)
    except (TypeError, ValueError):
        raise ValueError("invalid %s: must be a finite number" % name)
    if not math.isfinite(val):
        raise ValueError("invalid %s: must be a finite number" % name)
    return val


def _clamp(val, lo, hi):
    if val < lo:
        return lo
    if val > hi:
        return hi
    return val


def _parse_node_offsets(raw_values):
    """Parse optional node_offsets parameter (JSON object or comma-separated node:sec pairs)."""
    offsets = {}
    for raw in raw_values:
        s = str(raw).strip()
        if not s:
            raise ValueError("invalid node_offsets: empty value")
        if s.startswith("{"):
            try:
                parsed = json.loads(s)
            except Exception:
                raise ValueError("invalid node_offsets: malformed JSON")
            if not isinstance(parsed, dict):
                raise ValueError("invalid node_offsets: expected JSON object")
            for k, v in parsed.items():
                if not isinstance(k, str) or not k.strip() or len(k.strip()) > MAX_NODE_ID_LEN:
                    raise ValueError("invalid node_offsets: invalid node id")
                val = _parse_finite_float(v, "node_offsets[%s]" % k.strip())
                offsets[k.strip()] = _clamp(val, MIN_CLOCK_SKEW_S, MAX_CLOCK_SKEW_S)
        else:
            for item in s.split(","):
                part = item.strip()
                if not part or ":" not in part:
                    raise ValueError("invalid node_offsets: expected node_id:seconds")
                nk, nv = part.rsplit(":", 1)
                nk = nk.strip()
                if not nk or len(nk) > MAX_NODE_ID_LEN:
                    raise ValueError("invalid node_offsets: invalid node id")
                val = _parse_finite_float(nv, "node_offsets[%s]" % nk)
                offsets[nk] = _clamp(val, MIN_CLOCK_SKEW_S, MAX_CLOCK_SKEW_S)
    return offsets


def parse_export_params(query_dict):
    """Parse and validate /api/export/geojson query parameters.

    query_dict is the dict returned by urllib.parse.parse_qs(query, keep_blank_values=True).
    Raises ValueError on malformed inputs (caller should return HTTP 400).
    Finite out-of-range max_fix_age_s and clock_skew_s values are clamped to safe bounds.
    """
    params = {
        "layers": DEFAULT_LAYERS,
        "max_fix_age_s": DEFAULT_MAX_FIX_AGE_S,
        "clock_skew_s": DEFAULT_CLOCK_SKEW_S,
        "since": None,
        "until": None,
        "node_id": None,
        "node_offsets": {},
    }
    if not query_dict:
        return params

    if "layers" in query_dict:
        raw_layers = []
        for entry in query_dict["layers"]:
            for part in str(entry).split(","):
                name = part.strip().lower()
                if name:
                    raw_layers.append(name)
        if not raw_layers:
            raise ValueError("invalid layers: must specify at least one layer")
        deduped = []
        seen = set()
        for name in raw_layers:
            if name not in VALID_LAYERS:
                raise ValueError("invalid layer %r; allowed: %s" % (name, ", ".join(VALID_LAYERS)))
            if name not in seen:
                seen.add(name)
                deduped.append(name)
        params["layers"] = tuple(deduped)

    if "max_fix_age_s" in query_dict:
        raw = query_dict["max_fix_age_s"][-1]
        val = _parse_finite_float(raw, "max_fix_age_s")
        params["max_fix_age_s"] = _clamp(val, MIN_MAX_FIX_AGE_S, MAX_MAX_FIX_AGE_S)

    if "clock_skew_s" in query_dict:
        raw = query_dict["clock_skew_s"][-1]
        val = _parse_finite_float(raw, "clock_skew_s")
        params["clock_skew_s"] = _clamp(val, MIN_CLOCK_SKEW_S, MAX_CLOCK_SKEW_S)

    if "since" in query_dict:
        raw = query_dict["since"][-1]
        params["since"] = _parse_finite_float(raw, "since")

    if "until" in query_dict:
        raw = query_dict["until"][-1]
        params["until"] = _parse_finite_float(raw, "until")

    if params["since"] is not None and params["until"] is not None:
        if params["since"] > params["until"]:
            raise ValueError("invalid time range: since must be <= until")

    if "node_id" in query_dict:
        raw_nid = str(query_dict["node_id"][-1]).strip()
        if not raw_nid or len(raw_nid) > MAX_NODE_ID_LEN:
            raise ValueError("invalid node_id")
        params["node_id"] = raw_nid

    if "node_offsets" in query_dict:
        params["node_offsets"] = _parse_node_offsets(query_dict["node_offsets"])

    return params


def get_table_columns(conn, table_name, batch_size=DEFAULT_BATCH_ROWS):
    """Return list of column names for an allowlisted table, or [] if it does not exist."""
    if table_name not in _ALLOWLISTED_TABLES:
        raise ValueError("disallowed table: %r" % (table_name,))
    limit = max(1, int(batch_size or DEFAULT_BATCH_ROWS))
    cur = conn.execute("PRAGMA table_info(%s)" % table_name)
    cols = []
    while True:
        batch = cur.fetchmany(limit)
        if not batch:
            break
        for row in batch:
            cols.append(row[1])
    return cols


def _build_gnss_query(cols, since=None, until=None, node_id=None):
    """Build explicit-column SELECT for gnss ordered by ts ASC."""
    selected = [c for c in _GNSS_NAMED_COLS if c in cols]
    if "ts" not in selected or "lat" not in selected or "lon" not in selected:
        return None, [], []
    clauses = []
    args = []
    if since is not None:
        clauses.append("ts >= ?")
        args.append(float(since))
    if until is not None:
        clauses.append("ts <= ?")
        args.append(float(until))
    if node_id is not None and "node_id" in selected:
        clauses.append("node_id = ?")
        args.append(node_id)
    sql = "SELECT %s FROM gnss" % ", ".join(selected)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY ts ASC"
    return sql, args, selected


def _iter_valid_gnss_fixes(
    conn,
    gnss_cols,
    since=None,
    until=None,
    node_id=None,
    batch_size=DEFAULT_BATCH_ROWS,
    invalid_counter=None,
):
    """Yield validated GNSS fix dicts ordered by raw ts ASC using bounded cursor batches."""
    limit = max(1, int(batch_size or DEFAULT_BATCH_ROWS))
    sql, args, selected = _build_gnss_query(gnss_cols, since=since, until=until, node_id=node_id)
    if sql is None:
        return
    idx = {name: i for i, name in enumerate(selected)}
    ts_i = idx["ts"]
    lat_i = idx["lat"]
    lon_i = idx["lon"]
    alt_i = idx.get("alt")
    sats_i = idx.get("sats")
    cn0_i = idx.get("cn0")
    nid_i = idx.get("node_id")

    cur = conn.execute(sql, args)
    while True:
        batch = cur.fetchmany(limit)
        if not batch:
            break
        for row in batch:
            ts_val = validate_ts(row[ts_i])
            coords = validate_gnss_coords(row[lat_i], row[lon_i])
            if ts_val is None or coords is None:
                if invalid_counter is not None:
                    invalid_counter[0] += 1
                continue
            lat_f, lon_f = coords
            yield {
                "ts": ts_val,
                "lat": lat_f,
                "lon": lon_f,
                "alt": row[alt_i] if alt_i is not None else None,
                "sats": row[sats_i] if sats_i is not None else None,
                "cn0": row[cn0_i] if cn0_i is not None else None,
                "node_id": row[nid_i] if nid_i is not None else None,
            }


def _iter_effective_gnss_fixes(
    conn,
    gnss_cols,
    clock_skew_s=0.0,
    node_offsets=None,
    since=None,
    until=None,
    node_id=None,
    batch_size=DEFAULT_BATCH_ROWS,
    invalid_counter=None,
):
    """Yield valid GNSS fixes ordered by effective timestamp `eff_ts`.

    Effective timestamp aligns GNSS clock to RF clock:
        eff_ts = raw_gnss_ts - (clock_skew_s + node_offsets.get(gnss_node_id, 0.0))

    When node_offsets is empty, fixes are already in eff_ts order (O(1) memory).
    When node_offsets is non-empty, a bounded min-heap of width `max_spread`
    reorders fixes into exact eff_ts order.
    """
    offsets = node_offsets or {}
    base_iter = _iter_valid_gnss_fixes(
        conn,
        gnss_cols,
        since=since,
        until=until,
        node_id=node_id,
        batch_size=batch_size,
        invalid_counter=invalid_counter,
    )
    if not offsets:
        for fix in base_iter:
            fix["eff_ts"] = fix["ts"] - clock_skew_s
            yield fix
        return

    all_offs = list(offsets.values()) + [0.0]
    min_off = min(all_offs)
    max_off = max(all_offs)
    max_spread = max_off - min_off

    heap = []
    seq = 0
    for fix in base_iter:
        raw_ts = fix["ts"]
        nid = fix.get("node_id")
        node_off = offsets.get(nid, 0.0) if nid is not None else 0.0
        eff_ts = raw_ts - (clock_skew_s + node_off)
        fix["eff_ts"] = eff_ts
        heapq.heappush(heap, (eff_ts, seq, fix))
        seq += 1
        # Any future fix has raw_ts >= current raw_ts, so its eff_ts >= raw_ts - clock_skew_s - max_off.
        safe_horizon = raw_ts - clock_skew_s - max_off
        while heap and heap[0][0] <= safe_horizon:
            yield heapq.heappop(heap)[2]
    while heap:
        yield heapq.heappop(heap)[2]


class StreamingGnssMatcher:
    """Bounded-memory two-pointer nearest-neighbor matcher over ordered GNSS fixes."""

    def __init__(
        self,
        conn,
        gnss_cols,
        max_fix_age_s=DEFAULT_MAX_FIX_AGE_S,
        clock_skew_s=DEFAULT_CLOCK_SKEW_S,
        node_offsets=None,
        since=None,
        until=None,
        node_id=None,
        batch_size=DEFAULT_BATCH_ROWS,
        invalid_counter=None,
    ):
        self.max_fix_age_s = float(max_fix_age_s)
        self.clock_skew_s = float(clock_skew_s)
        self.node_offsets = dict(node_offsets) if node_offsets else {}

        offsets = self.node_offsets
        extra_skew = abs(self.clock_skew_s)
        if offsets:
            extra_skew += max(abs(v) for v in offsets.values())
        pad = self.max_fix_age_s + extra_skew

        gnss_since = (since - pad) if since is not None else None
        gnss_until = (until + pad) if until is not None else None

        self._iter = _iter_effective_gnss_fixes(
            conn,
            gnss_cols,
            clock_skew_s=self.clock_skew_s,
            node_offsets=self.node_offsets,
            since=gnss_since,
            until=gnss_until,
            node_id=node_id,
            batch_size=batch_size,
            invalid_counter=invalid_counter,
        )
        self._prev = None
        self._curr = self._next_fix()

    def _next_fix(self):
        try:
            return next(self._iter)
        except StopIteration:
            return None

    def match(self, rf_ts):
        """Return (fix_dict, fix_age_ms) for nearest GNSS fix within max_fix_age_s, or None.

        Requires rf_ts values to be passed in non-decreasing order.
        """
        while self._curr is not None and self._curr["eff_ts"] < rf_ts:
            self._prev = self._curr
            self._curr = self._next_fix()

        best = None
        best_diff = None
        if self._prev is not None:
            d_prev = abs(rf_ts - self._prev["eff_ts"])
            best = self._prev
            best_diff = d_prev
        if self._curr is not None:
            d_curr = abs(self._curr["eff_ts"] - rf_ts)
            if best_diff is None or d_curr < best_diff:
                best = self._curr
                best_diff = d_curr

        if best is None or best_diff > self.max_fix_age_s:
            return None
        fix_age_ms = int(round(best_diff * 1000.0))
        return best, fix_age_ms


def _make_point_feature(lon, lat, properties):
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [lon, lat]},
        "properties": properties,
    }


def _attach_correlation_props(props, feature_kind, fix, fix_age_ms, rf_node_id=None):
    props["feature_kind"] = feature_kind
    props["fix_age_ms"] = fix_age_ms
    props["gnss_ts"] = fix["ts"]
    if rf_node_id is not None:
        props["node_id"] = rf_node_id
    gnss_nid = fix.get("node_id")
    if gnss_nid is not None:
        props["gnss_node_id"] = gnss_nid
    return props


def _iter_gnss_features(
    conn,
    gnss_cols,
    since=None,
    until=None,
    node_id=None,
    batch_size=DEFAULT_BATCH_ROWS,
    invalid_counter=None,
):
    for fix in _iter_valid_gnss_fixes(
        conn,
        gnss_cols,
        since=since,
        until=until,
        node_id=node_id,
        batch_size=batch_size,
        invalid_counter=invalid_counter,
    ):
        props = {
            "ts": fix["ts"],
            "alt": fix["alt"],
            "sats": fix["sats"],
            "cn0": fix["cn0"],
            "feature_kind": "gnss",
        }
        if fix["node_id"] is not None:
            props["node_id"] = fix["node_id"]
        yield _make_point_feature(fix["lon"], fix["lat"], props)


def _iter_wifi_features(
    conn,
    wifi_cols,
    gnss_cols,
    matcher,
    since=None,
    until=None,
    node_id=None,
    batch_size=DEFAULT_BATCH_ROWS,
    unmatched_counter=None,
):
    limit = max(1, int(batch_size or DEFAULT_BATCH_ROWS))
    selected = [c for c in _WIFI_NAMED_COLS if c in wifi_cols]
    if not selected:
        return

    has_last = "last" in selected
    has_bssid = "bssid" in selected
    has_node_id = "node_id" in selected
    rssi_cols = get_table_columns(conn, "rssi_hist", batch_size=limit)
    has_rssi_hist = "key" in rssi_cols and "ts" in rssi_cols

    def _emit_wifi_row(row_dict, obs_ts):
        ts_val = validate_ts(obs_ts)
        if ts_val is None:
            if unmatched_counter is not None:
                unmatched_counter[0] += 1
            return None
        matched = matcher.match(ts_val)
        if matched is None:
            if unmatched_counter is not None:
                unmatched_counter[0] += 1
            return None
        fix, fix_age_ms = matched
        props = {"ts": ts_val}
        for col in ("bssid", "ssid", "chan", "mhz", "rssi", "cipher", "vendor", "first", "last"):
            if col in row_dict:
                props[col] = row_dict[col]
        _attach_correlation_props(props, "wifi", fix, fix_age_ms, rf_node_id=row_dict.get("node_id"))
        return _make_point_feature(fix["lon"], fix["lat"], props)

    if has_last:
        clauses = ["last IS NOT NULL"]
        args = []
        if since is not None:
            clauses.append("last >= ?")
            args.append(float(since))
        if until is not None:
            clauses.append("last <= ?")
            args.append(float(until))
        if node_id is not None and has_node_id:
            clauses.append("node_id = ?")
            args.append(node_id)
        sql = "SELECT %s FROM wifi WHERE %s ORDER BY last ASC" % (
            ", ".join(selected),
            " AND ".join(clauses),
        )
        cur = conn.execute(sql, args)
        while True:
            batch = cur.fetchmany(limit)
            if not batch:
                break
            for row in batch:
                row_dict = {selected[i]: row[i] for i in range(len(selected))}
                feat = _emit_wifi_row(row_dict, row_dict.get("last"))
                if feat is not None:
                    yield feat

        # Count wifi rows with NULL last (cannot correlate without a timestamp unless rssi_hist has one).
        null_clauses = ["last IS NULL"]
        null_args = []
        if node_id is not None and has_node_id:
            null_clauses.append("node_id = ?")
            null_args.append(node_id)
        if has_bssid and has_rssi_hist:
            fallback_matcher = StreamingGnssMatcher(
                conn,
                gnss_cols,
                max_fix_age_s=matcher.max_fix_age_s,
                clock_skew_s=matcher.clock_skew_s,
                node_offsets=matcher.node_offsets,
                since=since,
                until=until,
                node_id=node_id,
                batch_size=limit,
            )
            w_select = ", ".join("w.%s" % c for c in selected)
            having_clauses = []
            fb_args = list(null_args)
            if since is not None:
                having_clauses.append("MAX(r.ts) >= ?")
                fb_args.append(float(since))
            if until is not None:
                having_clauses.append("MAX(r.ts) <= ?")
                fb_args.append(float(until))
            fb_sql = (
                "SELECT %s, MAX(r.ts) AS rssi_ts "
                "FROM wifi w "
                "LEFT JOIN rssi_hist r ON lower(r.key) = 'w:' || lower(w.bssid) "
                "WHERE %s "
                "GROUP BY w.rowid "
                "%s"
                "ORDER BY rssi_ts ASC"
            ) % (
                w_select,
                " AND ".join("w.%s" % cl for cl in null_clauses),
                ("HAVING " + " AND ".join(having_clauses) + " ") if having_clauses else "",
            )
            fb_cur = conn.execute(fb_sql, fb_args)
            while True:
                fb_batch = fb_cur.fetchmany(limit)
                if not fb_batch:
                    break
                for row in fb_batch:
                    row_dict = {selected[i]: row[i] for i in range(len(selected))}
                    obs_ts = row[len(selected)]
                    ts_val = validate_ts(obs_ts)
                    if ts_val is None:
                        if unmatched_counter is not None:
                            unmatched_counter[0] += 1
                        continue
                    matched = fallback_matcher.match(ts_val)
                    if matched is None:
                        if unmatched_counter is not None:
                            unmatched_counter[0] += 1
                        continue
                    fix, fix_age_ms = matched
                    props = {"ts": ts_val}
                    for col in ("bssid", "ssid", "chan", "mhz", "rssi", "cipher", "vendor", "first", "last"):
                        if col in row_dict:
                            props[col] = row_dict[col]
                    _attach_correlation_props(props, "wifi", fix, fix_age_ms, rf_node_id=row_dict.get("node_id"))
                    yield _make_point_feature(fix["lon"], fix["lat"], props)
        else:
            null_cur = conn.execute(
                "SELECT 1 FROM wifi WHERE %s" % " AND ".join(null_clauses),
                null_args,
            )
            while True:
                nbatch = null_cur.fetchmany(limit)
                if not nbatch:
                    break
                if unmatched_counter is not None:
                    unmatched_counter[0] += len(nbatch)
    elif has_bssid and has_rssi_hist:
        w_select = ", ".join("w.%s" % c for c in selected)
        where_clauses = []
        args = []
        if node_id is not None and has_node_id:
            where_clauses.append("w.node_id = ?")
            args.append(node_id)
        having_clauses = []
        if since is not None:
            having_clauses.append("MAX(r.ts) >= ?")
            args.append(float(since))
        if until is not None:
            having_clauses.append("MAX(r.ts) <= ?")
            args.append(float(until))
        sql = (
            "SELECT %s, MAX(r.ts) AS rssi_ts "
            "FROM wifi w "
            "LEFT JOIN rssi_hist r ON lower(r.key) = 'w:' || lower(w.bssid) "
            "%s"
            "GROUP BY w.rowid "
            "%s"
            "ORDER BY rssi_ts ASC"
        ) % (
            w_select,
            ("WHERE " + " AND ".join(where_clauses) + " ") if where_clauses else "",
            ("HAVING " + " AND ".join(having_clauses) + " ") if having_clauses else "",
        )
        cur = conn.execute(sql, args)
        while True:
            batch = cur.fetchmany(limit)
            if not batch:
                break
            for row in batch:
                row_dict = {selected[i]: row[i] for i in range(len(selected))}
                feat = _emit_wifi_row(row_dict, row[len(selected)])
                if feat is not None:
                    yield feat
    else:
        # No timestamp source for wifi rows; count as unmatched without fabricating coords.
        cur = conn.execute("SELECT 1 FROM wifi")
        while True:
            batch = cur.fetchmany(limit)
            if not batch:
                break
            if unmatched_counter is not None:
                unmatched_counter[0] += len(batch)


def _iter_cells_features(
    conn,
    cells_cols,
    matcher,
    parse_cells_fn=None,
    earfcn_mhz_fn=None,
    since=None,
    until=None,
    node_id=None,
    batch_size=DEFAULT_BATCH_ROWS,
    unmatched_counter=None,
):
    limit = max(1, int(batch_size or DEFAULT_BATCH_ROWS))
    selected = [c for c in _CELLS_NAMED_COLS if c in cells_cols]
    if "ts" not in selected:
        return
    clauses = []
    args = []
    if since is not None:
        clauses.append("ts >= ?")
        args.append(float(since))
    if until is not None:
        clauses.append("ts <= ?")
        args.append(float(until))
    if node_id is not None and "node_id" in selected:
        clauses.append("node_id = ?")
        args.append(node_id)
    sql = "SELECT %s FROM cells" % ", ".join(selected)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY ts ASC"

    cur = conn.execute(sql, args)
    while True:
        batch = cur.fetchmany(limit)
        if not batch:
            break
        for row in batch:
            row_dict = {selected[i]: row[i] for i in range(len(selected))}
            ts_val = validate_ts(row_dict.get("ts"))
            raw_data = row_dict.get("data")
            parsed_cells = parse_cells_fn(raw_data) if (parse_cells_fn and raw_data is not None) else []
            if ts_val is None:
                if unmatched_counter is not None:
                    unmatched_counter[0] += max(1, len(parsed_cells))
                continue
            matched = matcher.match(ts_val)
            if matched is None:
                if unmatched_counter is not None:
                    unmatched_counter[0] += max(1, len(parsed_cells))
                continue
            fix, fix_age_ms = matched
            rf_nid = row_dict.get("node_id")
            if parsed_cells:
                for cell in parsed_cells:
                    props = {"ts": ts_val}
                    if "sim" in row_dict:
                        props["sim"] = row_dict["sim"]
                    pci = cell.get("pci")
                    earfcn = cell.get("earfcn")
                    if pci is not None:
                        props["pci"] = pci
                    if earfcn is not None:
                        props["earfcn"] = earfcn
                        if earfcn_mhz_fn is not None:
                            mhz = earfcn_mhz_fn(earfcn)
                            if mhz is not None:
                                props["mhz"] = mhz
                    for extra_k in ("band", "rsrp", "rsrq", "rssi", "snr", "mib", "plmn", "tac", "cid"):
                        if extra_k in cell and cell[extra_k] is not None:
                            props[extra_k] = cell[extra_k]
                    _attach_correlation_props(props, "cells", fix, fix_age_ms, rf_node_id=rf_nid)
                    yield _make_point_feature(fix["lon"], fix["lat"], props)
            else:
                props = {"ts": ts_val}
                if "sim" in row_dict:
                    props["sim"] = row_dict["sim"]
                if "data" in row_dict:
                    props["data"] = raw_data
                _attach_correlation_props(props, "cells", fix, fix_age_ms, rf_node_id=rf_nid)
                yield _make_point_feature(fix["lon"], fix["lat"], props)


def _iter_sib1_features(
    conn,
    sib1_cols,
    matcher,
    earfcn_mhz_fn=None,
    since=None,
    until=None,
    node_id=None,
    batch_size=DEFAULT_BATCH_ROWS,
    unmatched_counter=None,
):
    limit = max(1, int(batch_size or DEFAULT_BATCH_ROWS))
    selected = [c for c in _SIB1_NAMED_COLS if c in sib1_cols]
    if "ts" not in selected:
        return
    clauses = []
    args = []
    if since is not None:
        clauses.append("ts >= ?")
        args.append(float(since))
    if until is not None:
        clauses.append("ts <= ?")
        args.append(float(until))
    if node_id is not None and "node_id" in selected:
        clauses.append("node_id = ?")
        args.append(node_id)
    sql = "SELECT %s FROM sib1" % ", ".join(selected)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY ts ASC"

    cur = conn.execute(sql, args)
    while True:
        batch = cur.fetchmany(limit)
        if not batch:
            break
        for row in batch:
            row_dict = {selected[i]: row[i] for i in range(len(selected))}
            ts_val = validate_ts(row_dict.get("ts"))
            if ts_val is None:
                if unmatched_counter is not None:
                    unmatched_counter[0] += 1
                continue
            matched = matcher.match(ts_val)
            if matched is None:
                if unmatched_counter is not None:
                    unmatched_counter[0] += 1
                continue
            fix, fix_age_ms = matched
            props = {"ts": ts_val}
            if "pci" in row_dict:
                props["pci"] = row_dict["pci"]
            if "earfcn" in row_dict:
                props["earfcn"] = row_dict["earfcn"]
                if earfcn_mhz_fn is not None and row_dict["earfcn"] is not None:
                    mhz = earfcn_mhz_fn(row_dict["earfcn"])
                    if mhz is not None:
                        props["mhz"] = mhz
            if "data" in row_dict:
                raw_data = row_dict["data"]
                if isinstance(raw_data, str):
                    try:
                        props["data"] = json.loads(raw_data)
                    except Exception:
                        props["data"] = raw_data
                else:
                    props["data"] = raw_data
            _attach_correlation_props(props, "sib1", fix, fix_age_ms, rf_node_id=row_dict.get("node_id"))
            yield _make_point_feature(fix["lon"], fix["lat"], props)


def _iter_events_features(
    conn,
    events_cols,
    matcher,
    since=None,
    until=None,
    node_id=None,
    batch_size=DEFAULT_BATCH_ROWS,
    unmatched_counter=None,
):
    limit = max(1, int(batch_size or DEFAULT_BATCH_ROWS))
    selected = [c for c in _EVENTS_NAMED_COLS if c in events_cols]
    if "ts" not in selected:
        return
    clauses = []
    args = []
    if since is not None:
        clauses.append("ts >= ?")
        args.append(float(since))
    if until is not None:
        clauses.append("ts <= ?")
        args.append(float(until))
    if node_id is not None and "node_id" in selected:
        clauses.append("node_id = ?")
        args.append(node_id)
    sql = "SELECT %s FROM events" % ", ".join(selected)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY ts ASC"

    cur = conn.execute(sql, args)
    while True:
        batch = cur.fetchmany(limit)
        if not batch:
            break
        for row in batch:
            row_dict = {selected[i]: row[i] for i in range(len(selected))}
            ts_val = validate_ts(row_dict.get("ts"))
            if ts_val is None:
                if unmatched_counter is not None:
                    unmatched_counter[0] += 1
                continue
            matched = matcher.match(ts_val)
            if matched is None:
                if unmatched_counter is not None:
                    unmatched_counter[0] += 1
                continue
            fix, fix_age_ms = matched
            props = {"ts": ts_val}
            for col in ("src", "kind", "data"):
                if col in row_dict:
                    props[col] = row_dict[col]
            _attach_correlation_props(props, "events", fix, fix_age_ms, rf_node_id=row_dict.get("node_id"))
            yield _make_point_feature(fix["lon"], fix["lat"], props)


def iter_correlated_geojson_from_conn(
    conn,
    layers=DEFAULT_LAYERS,
    max_fix_age_s=DEFAULT_MAX_FIX_AGE_S,
    clock_skew_s=DEFAULT_CLOCK_SKEW_S,
    since=None,
    until=None,
    node_id=None,
    node_offsets=None,
    batch_size=DEFAULT_BATCH_ROWS,
    parse_cells_fn=None,
    earfcn_mhz_fn=None,
):
    """Stream an RFC 7946 GeoJSON FeatureCollection from an existing SQLite connection."""
    limit = max(1, int(batch_size or DEFAULT_BATCH_ROWS))
    req_layers = tuple(layers) if layers else DEFAULT_LAYERS
    max_age = _clamp(float(max_fix_age_s), MIN_MAX_FIX_AGE_S, MAX_MAX_FIX_AGE_S)
    skew = _clamp(float(clock_skew_s), MIN_CLOCK_SKEW_S, MAX_CLOCK_SKEW_S)
    offsets = {
        str(k): _clamp(float(v), MIN_CLOCK_SKEW_S, MAX_CLOCK_SKEW_S)
        for k, v in (node_offsets or {}).items()
    }

    started = False
    try:
        gnss_cols = get_table_columns(conn, "gnss", batch_size=limit)
        has_gnss_table = bool(gnss_cols)

        skipped_layers = []
        invalid_gnss = [0]
        invalid_counted = False
        unmatched_by_layer = {}
        counts = {}

        started = True
        yield '{"type": "FeatureCollection", "features": ['
        first = True
        buf = []

        def _flush_buf():
            nonlocal first
            if not buf:
                return ""
            if first:
                chunk = ", ".join(buf)
                first = False
            else:
                chunk = ", " + ", ".join(buf)
            buf.clear()
            return chunk

        for layer in req_layers:
            if layer == "gnss":
                if not has_gnss_table:
                    skipped_layers.append("gnss")
                    continue
                counts["gnss"] = 0
                invalid_counted = True
                for feat in _iter_gnss_features(
                    conn,
                    gnss_cols,
                    since=since,
                    until=until,
                    node_id=node_id,
                    batch_size=limit,
                    invalid_counter=invalid_gnss,
                ):
                    counts["gnss"] += 1
                    buf.append(json.dumps(feat))
                    if len(buf) >= limit:
                        yield _flush_buf()
                if buf:
                    yield _flush_buf()
                continue

            table_cols = get_table_columns(conn, layer, batch_size=limit)
            if not table_cols:
                skipped_layers.append(layer)
                continue

            unmatched_layer = [0]
            counts[layer] = 0

            if not has_gnss_table:
                # Table exists, but no gnss table -> zero synthetic coordinates.
                if "gnss" not in skipped_layers:
                    skipped_layers.append("gnss")
                cur = conn.execute("SELECT 1 FROM %s" % layer)
                while True:
                    b = cur.fetchmany(limit)
                    if not b:
                        break
                    unmatched_layer[0] += len(b)
                unmatched_by_layer[layer] = unmatched_layer[0]
                continue

            inv_arg = None if invalid_counted else invalid_gnss
            invalid_counted = True
            matcher = StreamingGnssMatcher(
                conn,
                gnss_cols,
                max_fix_age_s=max_age,
                clock_skew_s=skew,
                node_offsets=offsets,
                since=since,
                until=until,
                node_id=node_id,
                batch_size=limit,
                invalid_counter=inv_arg,
            )

            if layer == "wifi":
                feat_iter = _iter_wifi_features(
                    conn,
                    table_cols,
                    gnss_cols,
                    matcher,
                    since=since,
                    until=until,
                    node_id=node_id,
                    batch_size=limit,
                    unmatched_counter=unmatched_layer,
                )
            elif layer == "cells":
                feat_iter = _iter_cells_features(
                    conn,
                    table_cols,
                    matcher,
                    parse_cells_fn=parse_cells_fn,
                    earfcn_mhz_fn=earfcn_mhz_fn,
                    since=since,
                    until=until,
                    node_id=node_id,
                    batch_size=limit,
                    unmatched_counter=unmatched_layer,
                )
            elif layer == "sib1":
                feat_iter = _iter_sib1_features(
                    conn,
                    table_cols,
                    matcher,
                    earfcn_mhz_fn=earfcn_mhz_fn,
                    since=since,
                    until=until,
                    node_id=node_id,
                    batch_size=limit,
                    unmatched_counter=unmatched_layer,
                )
            elif layer == "events":
                feat_iter = _iter_events_features(
                    conn,
                    table_cols,
                    matcher,
                    since=since,
                    until=until,
                    node_id=node_id,
                    batch_size=limit,
                    unmatched_counter=unmatched_layer,
                )
            else:
                continue

            for feat in feat_iter:
                counts[layer] += 1
                buf.append(json.dumps(feat))
                if len(buf) >= limit:
                    yield _flush_buf()
            if buf:
                yield _flush_buf()
            unmatched_by_layer[layer] = unmatched_layer[0]

        meta = {
            "note": _GEOJSON_NOTE,
            "layers": list(req_layers),
            "skipped_layers": skipped_layers,
            "max_fix_age_s": max_age,
            "clock_skew_s": skew,
            "invalid_gnss": invalid_gnss[0],
            "unmatched": sum(unmatched_by_layer.values()),
            "counts": counts,
        }
        if unmatched_by_layer:
            meta["unmatched_by_layer"] = unmatched_by_layer
        if offsets:
            meta["node_offsets"] = offsets
        if since is not None:
            meta["since"] = since
        if until is not None:
            meta["until"] = until
        if node_id is not None:
            meta["node_id"] = node_id

        yield '], "meta": ' + json.dumps(meta) + "}"
    except Exception as e:
        if started:
            yield '], "meta": ' + json.dumps({"err": str(e)}) + "}"
        else:
            yield json.dumps({"type": "FeatureCollection", "features": [], "meta": {"err": str(e)}})


def iter_correlated_geojson(
    conn_factory,
    layers=DEFAULT_LAYERS,
    max_fix_age_s=DEFAULT_MAX_FIX_AGE_S,
    clock_skew_s=DEFAULT_CLOCK_SKEW_S,
    since=None,
    until=None,
    node_id=None,
    node_offsets=None,
    batch_size=DEFAULT_BATCH_ROWS,
    parse_cells_fn=None,
    earfcn_mhz_fn=None,
):
    """Stream an RFC 7946 GeoJSON FeatureCollection in bounded batches."""
    try:
        with contextlib.closing(conn_factory()) as conn:
            yield from iter_correlated_geojson_from_conn(
                conn,
                layers=layers,
                max_fix_age_s=max_fix_age_s,
                clock_skew_s=clock_skew_s,
                since=since,
                until=until,
                node_id=node_id,
                node_offsets=node_offsets,
                batch_size=batch_size,
                parse_cells_fn=parse_cells_fn,
                earfcn_mhz_fn=earfcn_mhz_fn,
            )
    except Exception as e:
        yield json.dumps({"type": "FeatureCollection", "features": [], "meta": {"err": str(e)}})


def has_valid_gnss_fix(conn, batch_size=DEFAULT_BATCH_ROWS):
    """Return True if gnss table exists and contains at least one valid fix."""
    limit = max(1, int(batch_size or DEFAULT_BATCH_ROWS))
    gnss_cols = get_table_columns(conn, "gnss", batch_size=limit)
    if not gnss_cols:
        return False
    for _ in _iter_valid_gnss_fixes(conn, gnss_cols, batch_size=limit):
        return True
    return False


def correlate_timestamps(
    conn,
    timestamps_asc,
    max_fix_age_s=DEFAULT_MAX_FIX_AGE_S,
    clock_skew_s=DEFAULT_CLOCK_SKEW_S,
    since=None,
    until=None,
    batch_size=DEFAULT_BATCH_ROWS,
):
    """Correlate a sorted sequence of timestamps against gnss fixes.

    Returns (matches_by_index, latest_fix) where:
      - matches_by_index is a list parallel to timestamps_asc containing either
        None or {"lat": ..., "lon": ..., "fix_age_ms": ..., "gnss_ts": ...}
      - latest_fix is the latest valid GNSS fix dict in the queried window (or None).
    """
    limit = max(1, int(batch_size or DEFAULT_BATCH_ROWS))
    gnss_cols = get_table_columns(conn, "gnss", batch_size=limit)
    if not gnss_cols:
        return [None] * len(timestamps_asc), None

    latest_fix = None
    sql, args, selected = _build_gnss_query(gnss_cols, since=since, until=until)
    if sql is not None:
        # Find latest valid fix in window without loading all rows.
        idx = {name: i for i, name in enumerate(selected)}
        rev_sql = sql.replace("ORDER BY ts ASC", "ORDER BY ts DESC")
        cur = conn.execute(rev_sql, args)
        while latest_fix is None:
            batch = cur.fetchmany(limit)
            if not batch:
                break
            for row in batch:
                ts_val = validate_ts(row[idx["ts"]])
                coords = validate_gnss_coords(row[idx["lat"]], row[idx["lon"]])
                if ts_val is not None and coords is not None:
                    latest_fix = {
                        "ts": ts_val,
                        "lat": coords[0],
                        "lon": coords[1],
                        "alt": row[idx["alt"]] if "alt" in idx else None,
                        "sats": row[idx["sats"]] if "sats" in idx else None,
                        "cn0": row[idx["cn0"]] if "cn0" in idx else None,
                    }
                    if "node_id" in idx and row[idx["node_id"]] is not None:
                        latest_fix["node_id"] = row[idx["node_id"]]
                    break

    if not timestamps_asc or latest_fix is None:
        return [None] * len(timestamps_asc), latest_fix

    matcher = StreamingGnssMatcher(
        conn,
        gnss_cols,
        max_fix_age_s=max_fix_age_s,
        clock_skew_s=clock_skew_s,
        since=since,
        until=until,
        batch_size=limit,
    )
    results = []
    for ts in timestamps_asc:
        ts_val = validate_ts(ts)
        if ts_val is None:
            results.append(None)
            continue
        matched = matcher.match(ts_val)
        if matched is None:
            results.append(None)
        else:
            fix, fix_age_ms = matched
            entry = {
                "lat": fix["lat"],
                "lon": fix["lon"],
                "fix_age_ms": fix_age_ms,
                "gnss_ts": fix["ts"],
            }
            if fix.get("node_id") is not None:
                entry["gnss_node_id"] = fix["node_id"]
            results.append(entry)
    return results, latest_fix
