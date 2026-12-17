#!/usr/bin/env python3
"""deck/lab/export_dataset.py — Self-contained .tar.gz dataset exporter with SHA-256 manifest.

Packages a capture session from /root/deck/lab/datasets.db into:
  /data/adb/edge-core/export/lab_<session_id>.tar.gz

Archive contents (under lab_<session_id>/):
  - tables/<table>.csv and tables/<table>.jsonl for all 8 tables
  - aligned_features.csv and aligned_features.jsonl (mono_ns-aligned window join)
  - manifest.json (row counts, boot_ids, reboot boundaries, clock discontinuities,
    sensor verdicts, and SHA-256 hashes of every archived file)
"""

import argparse
import csv
import hashlib
import io
import json
import os
import statistics
import sys
import tarfile
import time

if not __package__:
    _DECK_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _DECK_ROOT not in sys.path:
        sys.path.insert(0, _DECK_ROOT)
    from lab import (  # type: ignore
        DEFAULT_DECODE_STATE,
        DEFAULT_EXPORT_DIR,
        DEFAULT_LAB_DB,
        TABLE_NAMES,
    )
    from lab.store import (  # type: ignore
        align_qc_ts,
        get_session,
        init_db,
        list_sessions,
        load_qc_offset,
        validate_session_id,
    )
else:
    from . import (
        DEFAULT_DECODE_STATE,
        DEFAULT_EXPORT_DIR,
        DEFAULT_LAB_DB,
        TABLE_NAMES,
    )
    from .store import (
        align_qc_ts,
        get_session,
        init_db,
        list_sessions,
        load_qc_offset,
        validate_session_id,
    )

ALIGNED_COLUMNS = [
    "session_id",
    "boot_id",
    "boot_seq",
    "reboot_boundary",
    "window_idx",
    "window_start_mono_ns",
    "window_end_mono_ns",
    "window_start_wall_ts",
    "clock_step_in_window",
    "label_room",
    "label_activity",
    "label_boundary",
    "label_note",
    "wifi_status",
    "wifi_bssid_count",
    "wifi_rssi_min",
    "wifi_rssi_max",
    "wifi_rssi_median",
    "wifi_top_bssid",
    "lte_phy_status",
    "lte_phy_count",
    "lte_rssi_median",
    "lte_rssi_last",
    "lte_qc_offset_status",
    "lte_rsrp",
    "lte_rsrq",
    "lte_mib_status",
    "lte_mib_count",
    "lte_dl_bw",
    "gnss_status",
    "gnss_lat",
    "gnss_lon",
    "gnss_alt_m",
    "imu_status",
    "imu_tick_count",
    "imu_accel_max_abs",
    "imu_gyro_max_abs",
    "imu_light_last",
]


def _rows_to_csv_bytes(columns, rows):
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow(["" if row.get(col) is None else row.get(col) for col in columns])
    return buf.getvalue().encode("utf-8")


def _rows_to_jsonl_bytes(rows):
    lines = [json.dumps(r, sort_keys=True) for r in rows]
    payload = ("\n".join(lines) + "\n") if lines else ""
    return payload.encode("utf-8")


def _fetch_table_rows(conn, table, session_id):
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
    if table == "sessions":
        order = "session_id ASC"
    else:
        order = "id ASC"
    rows = conn.execute(
        f"SELECT * FROM {table} WHERE session_id = ? ORDER BY {order}", (session_id,)
    ).fetchall()
    return cols, [dict(r) for r in rows]


def _apply_export_qc_alignment(rows, fallback_qc_offset):
    """If a captured LTE row lacked qc_offset at capture time, optionally align with decode_state.json."""
    if fallback_qc_offset is None:
        return rows
    out = []
    for r in rows:
        item = dict(r)
        if item.get("qc_ts") is not None and item.get("qc_aligned_ts") is None:
            aligned, off, status = align_qc_ts(item.get("qc_ts"), fallback_qc_offset)
            item["qc_aligned_ts"] = aligned
            item["qc_offset"] = off
            item["qc_offset_status"] = status
        out.append(item)
    return out


def _collect_ordered_boots(tables):
    seen = []
    order_candidates = []
    for tname in ("clock_anchors", "wifi_scans", "lte_phy", "lte_mib", "gnss_obs", "imu_ticks", "label_events"):
        for r in tables[tname]:
            bid = r.get("boot_id")
            if bid:
                order_candidates.append((float(r.get("wall_ts") or 0.0), int(r.get("mono_ns") or 0), bid))
    order_candidates.sort(key=lambda x: (x[0], x[1]))
    for _, _, bid in order_candidates:
        if bid not in seen:
            seen.append(bid)
    if not seen and tables["sessions"]:
        sb = tables["sessions"][0].get("start_boot_id")
        if sb:
            seen.append(sb)
    return seen


def _build_aligned_features(session_id, tables, window_s=15.0):
    """Join all sensor streams into monotonic windows per boot_id without fabricating values."""
    window_ns = max(1, int(round(float(window_s) * 1e9)))
    boot_ids = _collect_ordered_boots(tables)
    boot_seq_map = {bid: idx for idx, bid in enumerate(boot_ids)}

    # Determine monotonic start per boot_id
    boot_min_mono = {}
    for tname in ("clock_anchors", "wifi_scans", "lte_phy", "lte_mib", "gnss_obs", "imu_ticks", "label_events"):
        for r in tables[tname]:
            bid = r.get("boot_id")
            m = r.get("mono_ns")
            if bid is not None and m is not None:
                m = int(m)
                if bid not in boot_min_mono or m < boot_min_mono[bid]:
                    boot_min_mono[bid] = m

    # Index rows by (boot_id, window_idx)
    buckets = {}

    def _bucket(bid, mono_ns):
        base = boot_min_mono.get(bid, int(mono_ns))
        widx = max(0, (int(mono_ns) - base) // window_ns)
        key = (bid, widx)
        if key not in buckets:
            buckets[key] = {
                "anchors": [],
                "wifi": [],
                "lte_phy": [],
                "lte_mib": [],
                "gnss": [],
                "imu": [],
                "wall_ts_samples": [],
            }
        return buckets[key]

    stream_map = (
        ("clock_anchors", "anchors"),
        ("wifi_scans", "wifi"),
        ("lte_phy", "lte_phy"),
        ("lte_mib", "lte_mib"),
        ("gnss_obs", "gnss"),
        ("imu_ticks", "imu"),
    )
    for tname, bkey in stream_map:
        for r in tables[tname]:
            bid = r.get("boot_id")
            m = r.get("mono_ns")
            if bid is None or m is None:
                continue
            b = _bucket(bid, m)
            b[bkey].append(r)
            if r.get("wall_ts") is not None:
                b["wall_ts_samples"].append((int(m), float(r["wall_ts"])))

    # Group labels by boot_id sorted by mono_ns
    labels_by_boot = {}
    for ev in tables["label_events"]:
        bid = ev.get("boot_id")
        if bid:
            labels_by_boot.setdefault(bid, []).append(ev)
    for bid in labels_by_boot:
        labels_by_boot[bid].sort(key=lambda r: (int(r["mono_ns"]), int(r["id"])))

    aligned_rows = []
    sorted_keys = sorted(buckets.keys(), key=lambda k: (boot_seq_map.get(k[0], 999999), k[1]))
    seen_boots = set()

    for bid, widx in sorted_keys:
        b = buckets[(bid, widx)]
        bseq = boot_seq_map.get(bid, 0)
        is_reboot_boundary = (bid not in seen_boots) and (bseq > 0)
        seen_boots.add(bid)

        base = boot_min_mono[bid]
        w_start = base + widx * window_ns
        w_end = w_start + window_ns

        wall_samples = sorted(b["wall_ts_samples"], key=lambda x: x[0])
        w_wall = wall_samples[0][1] if wall_samples else None

        clock_step = any(int(a.get("discontinuity") or 0) == 1 for a in b["anchors"])

        # Active label as of w_end within same boot
        active_label = None
        for ev in labels_by_boot.get(bid, []):
            if int(ev["mono_ns"]) <= w_end:
                active_label = ev
            else:
                break

        # Wi-Fi aggregation
        wifi_live = [r for r in b["wifi"] if r.get("status") == "LIVE" and r.get("rssi") is not None]
        if wifi_live:
            wifi_status = "LIVE"
            bssids = {r.get("bssid") for r in wifi_live if r.get("bssid")}
            rssis = [int(r["rssi"]) for r in wifi_live]
            top_row = max(wifi_live, key=lambda r: int(r["rssi"]))
            wifi_bssid_count = len(bssids)
            wifi_rssi_min = min(rssis)
            wifi_rssi_max = max(rssis)
            wifi_rssi_median = float(statistics.median(rssis))
            wifi_top_bssid = top_row.get("bssid")
        else:
            wifi_status = "STANDBY"
            wifi_bssid_count = 0
            wifi_rssi_min = None
            wifi_rssi_max = None
            wifi_rssi_median = None
            wifi_top_bssid = None

        # LTE PHY aggregation
        phy_live = [r for r in b["lte_phy"] if r.get("status") == "LIVE" and r.get("rssi") is not None]
        if phy_live:
            lte_phy_status = "LIVE"
            prssis = [int(r["rssi"]) for r in phy_live]
            lte_phy_count = len(phy_live)
            lte_rssi_median = float(statistics.median(prssis))
            lte_rssi_last = prssis[-1]
            statuses = {r.get("qc_offset_status") for r in phy_live}
            lte_qc_offset_status = "APPLIED" if "APPLIED" in statuses else "UNAVAILABLE"
            rsrps = [r["rsrp"] for r in phy_live if r.get("rsrp") is not None]
            rsrqs = [r["rsrq"] for r in phy_live if r.get("rsrq") is not None]
            lte_rsrp = float(statistics.median(rsrps)) if rsrps else None
            lte_rsrq = float(statistics.median(rsrqs)) if rsrqs else None
        else:
            lte_phy_status = "STANDBY"
            lte_phy_count = 0
            lte_rssi_median = None
            lte_rssi_last = None
            lte_qc_offset_status = "UNAVAILABLE"
            lte_rsrp = None
            lte_rsrq = None

        # LTE MIB aggregation
        mib_live = [r for r in b["lte_mib"] if r.get("status") == "LIVE"]
        if mib_live:
            lte_mib_status = "LIVE"
            lte_mib_count = len(mib_live)
            lte_dl_bw = mib_live[-1].get("dl_bw")
        else:
            lte_mib_status = "STANDBY"
            lte_mib_count = 0
            lte_dl_bw = None

        # GNSS aggregation
        gnss_live = [r for r in b["gnss"] if r.get("status") == "LIVE"]
        gnss_nofix = [r for r in b["gnss"] if r.get("status") == "NO_FIX"]
        if gnss_live:
            last_g = gnss_live[-1]
            gnss_status = "LIVE"
            gnss_lat = last_g.get("lat")
            gnss_lon = last_g.get("lon")
            gnss_alt_m = last_g.get("alt_m")
        elif gnss_nofix:
            gnss_status = "NO_FIX"
            gnss_lat = None
            gnss_lon = None
            gnss_alt_m = None
        else:
            gnss_status = "STANDBY"
            gnss_lat = None
            gnss_lon = None
            gnss_alt_m = None

        # IMU aggregation
        imu_live = [r for r in b["imu"] if r.get("status") == "LIVE"]
        if imu_live:
            imu_status = "LIVE"
            imu_tick_count = len(imu_live)
            accels = [float(r["accel_max_abs"]) for r in imu_live if r.get("accel_max_abs") is not None]
            gyros = [float(r["gyro_max_abs"]) for r in imu_live if r.get("gyro_max_abs") is not None]
            lights = [float(r["light_last"]) for r in imu_live if r.get("light_last") is not None]
            imu_accel_max_abs = max(accels) if accels else None
            imu_gyro_max_abs = max(gyros) if gyros else None
            imu_light_last = lights[-1] if lights else None
        else:
            imu_status = "STANDBY"
            imu_tick_count = 0
            imu_accel_max_abs = None
            imu_gyro_max_abs = None
            imu_light_last = None

        aligned_rows.append(
            {
                "session_id": session_id,
                "boot_id": bid,
                "boot_seq": bseq,
                "reboot_boundary": 1 if is_reboot_boundary else 0,
                "window_idx": widx,
                "window_start_mono_ns": w_start,
                "window_end_mono_ns": w_end,
                "window_start_wall_ts": w_wall,
                "clock_step_in_window": 1 if clock_step else 0,
                "label_room": active_label.get("room") if active_label else None,
                "label_activity": active_label.get("activity") if active_label else None,
                "label_boundary": active_label.get("boundary") if active_label else None,
                "label_note": active_label.get("note") if active_label else None,
                "wifi_status": wifi_status,
                "wifi_bssid_count": wifi_bssid_count,
                "wifi_rssi_min": wifi_rssi_min,
                "wifi_rssi_max": wifi_rssi_max,
                "wifi_rssi_median": wifi_rssi_median,
                "wifi_top_bssid": wifi_top_bssid,
                "lte_phy_status": lte_phy_status,
                "lte_phy_count": lte_phy_count,
                "lte_rssi_median": lte_rssi_median,
                "lte_rssi_last": lte_rssi_last,
                "lte_qc_offset_status": lte_qc_offset_status,
                "lte_rsrp": lte_rsrp,
                "lte_rsrq": lte_rsrq,
                "lte_mib_status": lte_mib_status,
                "lte_mib_count": lte_mib_count,
                "lte_dl_bw": lte_dl_bw,
                "gnss_status": gnss_status,
                "gnss_lat": gnss_lat,
                "gnss_lon": gnss_lon,
                "gnss_alt_m": gnss_alt_m,
                "imu_status": imu_status,
                "imu_tick_count": imu_tick_count,
                "imu_accel_max_abs": imu_accel_max_abs,
                "imu_gyro_max_abs": imu_gyro_max_abs,
                "imu_light_last": imu_light_last,
            }
        )

    return aligned_rows, boot_ids


def _sensor_verdicts(tables):
    def _verdict(rows, allow_nofix=False):
        live = sum(1 for r in rows if r.get("status") == "LIVE")
        nofix = sum(1 for r in rows if r.get("status") == "NO_FIX")
        if live > 0:
            status = "LIVE"
        elif allow_nofix and nofix > 0:
            status = "NO_FIX"
        else:
            status = "STANDBY"
        return {"status": status, "live_rows": live, "total_rows": len(rows)}

    lte_phy_v = _verdict(tables["lte_phy"])
    applied = sum(1 for r in tables["lte_phy"] if r.get("qc_offset_status") == "APPLIED")
    lte_phy_v["qc_offset_applied_rows"] = applied
    lte_phy_v["qc_offset_status"] = "APPLIED" if applied > 0 else "UNAVAILABLE"

    lte_mib_v = _verdict(tables["lte_mib"])
    mib_applied = sum(1 for r in tables["lte_mib"] if r.get("qc_offset_status") == "APPLIED")
    lte_mib_v["qc_offset_applied_rows"] = mib_applied
    lte_mib_v["qc_offset_status"] = "APPLIED" if mib_applied > 0 else "UNAVAILABLE"

    return {
        "wifi": _verdict(tables["wifi_scans"]),
        "lte_phy": lte_phy_v,
        "lte_mib": lte_mib_v,
        "gnss": _verdict(tables["gnss_obs"], allow_nofix=True),
        "imu": _verdict(tables["imu_ticks"]),
    }


def export_session(
    session_id=None,
    db_path=DEFAULT_LAB_DB,
    out_dir=DEFAULT_EXPORT_DIR,
    window_s=15.0,
    decode_state_path=DEFAULT_DECODE_STATE,
):
    """Export a single session to <out_dir>/lab_<session_id>.tar.gz and return metadata dict."""
    conn = init_db(db_path)
    try:
        if session_id is None:
            sessions = list_sessions(conn, limit=1)
            if not sessions:
                raise LookupError("no sessions found in datasets.db")
            sess = sessions[0]
        else:
            validate_session_id(session_id)
            sess = get_session(conn, session_id)
            if sess is None:
                raise LookupError(f"session not found: {session_id!r}")
        sid = sess["session_id"]

        fallback_qc_offset = load_qc_offset(decode_state_path) if decode_state_path else None

        table_cols = {}
        tables = {}
        for t in TABLE_NAMES:
            cols, rows = _fetch_table_rows(conn, t, sid)
            if t in ("lte_phy", "lte_mib"):
                rows = _apply_export_qc_alignment(rows, fallback_qc_offset)
            table_cols[t] = cols
            tables[t] = rows
    finally:
        conn.close()

    aligned_rows, boot_ids = _build_aligned_features(sid, tables, window_s=window_s)

    discontinuities = [
        {
            "id": r["id"],
            "boot_id": r["boot_id"],
            "mono_ns": r["mono_ns"],
            "wall_ts": r["wall_ts"],
            "delta_mono_s": r["delta_mono_s"],
            "delta_wall_s": r["delta_wall_s"],
            "drift_s": r["drift_s"],
            "reason": r["reason"],
        }
        for r in tables["clock_anchors"]
        if int(r.get("discontinuity") or 0) == 1
    ]

    reboot_transitions = []
    for idx in range(1, len(boot_ids)):
        reboot_transitions.append({"from_boot_id": boot_ids[idx - 1], "to_boot_id": boot_ids[idx]})

    prefix = f"lab_{sid}"
    payloads = {}
    for t in TABLE_NAMES:
        payloads[f"{prefix}/tables/{t}.csv"] = _rows_to_csv_bytes(table_cols[t], tables[t])
        payloads[f"{prefix}/tables/{t}.jsonl"] = _rows_to_jsonl_bytes(tables[t])

    payloads[f"{prefix}/aligned_features.csv"] = _rows_to_csv_bytes(ALIGNED_COLUMNS, aligned_rows)
    payloads[f"{prefix}/aligned_features.jsonl"] = _rows_to_jsonl_bytes(aligned_rows)

    file_hashes = {}
    for rel_path in sorted(payloads.keys()):
        raw = payloads[rel_path]
        file_hashes[rel_path] = {
            "sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": len(raw),
        }

    row_counts = {t: len(tables[t]) for t in TABLE_NAMES}
    row_counts["aligned_features"] = len(aligned_rows)

    manifest = {
        "schema_version": "1.0",
        "session_id": sid,
        "session": sess,
        "exported_at_wall_ts": time.time(),
        "window_s": float(window_s),
        "row_counts": row_counts,
        "boot_ids": boot_ids,
        "reboot_boundaries": len(reboot_transitions),
        "reboot_transitions": reboot_transitions,
        "clock_discontinuities": discontinuities,
        "sensor_verdicts": _sensor_verdicts(tables),
        "files": file_hashes,
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")

    os.makedirs(out_dir, exist_ok=True)
    archive_path = os.path.join(out_dir, f"lab_{sid}.tar.gz")
    tmp_path = archive_path + f".tmp.{os.getpid()}"
    mtime = int(time.time())

    try:
        with tarfile.open(tmp_path, "w:gz") as tf:
            for rel_path in sorted(payloads.keys()):
                raw = payloads[rel_path]
                info = tarfile.TarInfo(name=rel_path)
                info.size = len(raw)
                info.mtime = mtime
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(raw))
            minfo = tarfile.TarInfo(name=f"{prefix}/manifest.json")
            minfo.size = len(manifest_bytes)
            minfo.mtime = mtime
            minfo.mode = 0o644
            tf.addfile(minfo, io.BytesIO(manifest_bytes))
        os.replace(tmp_path, archive_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    with open(archive_path, "rb") as af:
        archive_sha256 = hashlib.sha256(af.read()).hexdigest()

    return {
        "ok": True,
        "session_id": sid,
        "archive": archive_path,
        "archive_sha256": archive_sha256,
        "row_counts": row_counts,
        "reboot_boundaries": len(reboot_transitions),
        "clock_discontinuities": len(discontinuities),
    }


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Export a Ghost Deck lab session to a verified .tar.gz archive")
    p.add_argument("--session-id", default=None, help="Session ID to export (defaults to most recent)")
    p.add_argument("--db", default=os.environ.get("DECK_LAB_DB", DEFAULT_LAB_DB))
    p.add_argument("--out-dir", default=DEFAULT_EXPORT_DIR)
    p.add_argument("--window-s", type=float, default=15.0)
    p.add_argument("--decode-state", default=DEFAULT_DECODE_STATE)
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        res = export_session(
            session_id=args.session_id,
            db_path=args.db,
            out_dir=args.out_dir,
            window_s=args.window_s,
            decode_state_path=args.decode_state,
        )
        print(json.dumps(res, sort_keys=True))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "err": str(exc)}, sort_keys=True), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
