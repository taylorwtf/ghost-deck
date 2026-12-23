#!/usr/bin/env python3
# modem_log.py — GHOST modem deep-telemetry logger (TB-X704V; runs INSIDE the chroot)
#
# What it records (all live sources; nothing fabricated):
#   * serving/neighbor cell history: 0xB0C0 RRC-OTA ext headers from the DLF rings
#     (pci, earfcn, channel) — works SIM-less per references/lte-dlf-decode.md
#   * PHY serving-cell level: 0xB112 (212 B) offset-17 i8 RSSI — field-verified
#     (-140..-20 gate; observed -127..-75, median ~-85); offset-22 i8 plausible
#     second-antenna RSSI (80% in-range, median -77) — UNCERTIFIED, labeled as such
#   * artifact state: lte_state.json / decoded_cells.json / phy_rssi.json + rf.db
#     latest phy/sib1/mib rows (read-only connects)
#   * band usage: deck UI EARFCN->band table (index.html) + deck_server earfcn_mhz mirror
#
# HONESTY VERDICT (verified 2026-12-11 on this hardware/build):
#   SIM ABSENT => modem never camps => no RRC measurementReport => RSRP/RSRQ are
#   NOT reachable. No vendor PHY field table exists for 0xB112 (qcsuper ships
#   none), so no RSRP/RSRQ offsets are certified. Snapshot lines carry
#   rsrp/rsrq = null + reason, never a synthetic value.
#   dumpsys telephony.registry yields no cell data either (verified: only a bare
#   mServiceState line; SIM ABSENT).
#
# Output: /data/local/modem.jsonl (chroot view; host path
#   /data/local/linux/data/local/modem.jsonl; symlinked at /data/local/modem.jsonl
#   for adb pull without chroot) + rf.db events(src='modem_log') for change lines.
# Cadence: 30 s snapshots + event-driven change lines. Single instance: /root/deck lockfile.
import errno, fcntl, json, os, sqlite3, struct, sys, time

CADENCE_S = 30
RING_DIRS = ("/root/deck/lte/usb_ring", "/root/deck/lte/ring")
OUT = "/data/local/modem.jsonl"
MAX_LOG_BYTES = 10 * 1024 * 1024
LOG_BACKUPS = 1
LOCK = "/root/deck/modem_log.lock"
STATE_F = "/root/deck/modem_log_state.json"
RFDB = "/root/deck/rf.db"
EDGE = "/data/adb/edge-core"
LOG_RRC_OTA, LOG_PHY_SERING = 0xB0C0, 0xB112
PHY_RSSI_OFF, PHY_RSSI2_OFF = 17, 22
GONE_AFTER_S = 900          # a cell not re-observed for this long => cell_gone

for _p in (os.path.dirname(os.path.abspath(__file__)), "/root/deck"):
    if _p and _p not in sys.path:
        sys.path.insert(0, _p)
import lte_decode  # production DLF walk: parse_ext, CH_NAMES, qc_ts — reused, not duplicated
from state_io import RotatingJsonlWriter, atomic_write_json
try:
    from monotonic_clock import compute_cadence_sleep, interval_due
except ImportError:  # pragma: no cover - package import path
    from deck.monotonic_clock import compute_cadence_sleep, interval_due

# EARFCN -> band: exact triples from the deck UI band table (index.html)
BAND_TABLE = [
    (1200, 1399, "B3"), (1400, 1649, "B5"), (1650, 1714, "B8"),
    (1750, 1784, "B20"), (1850, 1919, "B28"), (1950, 1999, "B25"),
    (2000, 2149, "B7"), (2150, 2179, "B13"), (2180, 2249, "B14"),
    (2250, 2299, "B12"), (2300, 2399, "B17"), (2600, 2649, "B38"),
    (2650, 2729, "B41"), (2730, 2849, "B42"), (2850, 2919, "B43"),
    (2920, 3019, "B48"),
]

def band_of(earfcn):
    try:
        e = int(earfcn)
    except (TypeError, ValueError):
        return None
    for lo, hi, b in BAND_TABLE:
        if lo <= e <= hi:
            return b
    return None

def mhz_of(earfcn):
    # mirror of deck_server.earfcn_mhz (same table on purpose; deck_server is not edited)
    try:
        e = int(earfcn)
    except (TypeError, ValueError):
        return None
    if 2000 <= e <= 3419:
        return round(2620.0 + 0.1 * (e - 2000), 1)
    if 1650 <= e <= 1734:
        return round(1805.0 + 0.1 * (e - 1650), 1)
    if 9660 <= e <= 9939:
        return round(1930.0 + 0.1 * (e - 9660), 1)
    return None

def jload(p, default=None):
    try:
        return json.load(open(p))
    except Exception:
        return default

def scan_ring_dirs(state):
    """Walk new DLF bytes in both rings. Returns (cells_new, phy_stats).
    cells_new: {(pci,earfcn): {first,last,ch}}  phy_stats: dict or None."""
    cells_new = {}
    rssis, rssis2 = [], []
    offs = state.setdefault("off", {})
    for d in RING_DIRS:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for name in names:
            if not name.endswith(".dlf"):
                continue
            path = os.path.join(d, name)
            try:
                sz = os.path.getsize(path)
            except OSError:
                continue
            off = offs.get(path, 0)
            if off > sz:
                off = 0                      # file replaced/truncated
            if off >= sz:
                continue
            try:
                f = open(path, "rb")
                f.seek(off)
                while True:
                    h = f.read(12)
                    if len(h) < 12:
                        break
                    ln, lt = struct.unpack("<HH", h[:4])
                    if ln < 12 or off + ln > sz:
                        break
                    body = f.read(ln - 12)
                    off += ln
                    if len(body) < ln - 12:
                        break
                    if lt == LOG_RRC_OTA:
                        try:
                            pr = lte_decode.parse_ext(body)
                        except Exception:
                            pr = None
                        if pr:
                            phy, freq, sfn, chtype, msg, ev = pr
                            ch_name = lte_decode.resolve_lte_channel(ev, chtype)
                            if isinstance(phy, int) and isinstance(freq, int):
                                k = (phy, freq)
                                e = cells_new.setdefault(k, {"ch": None, "recs": 0})
                                e["recs"] += 1
                                if e["ch"] is None:
                                    e["ch"] = ch_name if ch_name is not None else hex(chtype)
                    elif lt == LOG_PHY_SERING and len(body) >= PHY_RSSI2_OFF + 1:
                        try:
                            q = struct.unpack("<Q", h[4:12])[0]
                            t = lte_decode.qc_ts(q)
                        except Exception:
                            t = time.time()
                        v = body[PHY_RSSI_OFF]
                        rssi = v - 256 if v >= 128 else v
                        if -140 <= rssi <= -20:
                            rssis.append((t, rssi))
                        v2 = body[PHY_RSSI2_OFF]
                        r2 = v2 - 256 if v2 >= 128 else v2
                        if -140 <= r2 <= -20:
                            rssis2.append(r2)
                f.close()
                offs[path] = off
            except Exception:
                pass
    if not rssis and not rssis2:
        return cells_new, None
    vals = sorted(r for _, r in rssis)
    stats = {"n": len(rssis), "n2": len(rssis2)}
    if vals:
        stats.update({"last": rssis[-1][1], "min": vals[0], "max": vals[-1],
                      "median": vals[len(vals) // 2], "t_last": rssis[-1][0]})
    if rssis2:
        s2 = sorted(rssis2)
        stats.update({"last2": rssis2[-1], "median2": s2[len(s2) // 2]})
    return cells_new, stats

def ring_feed_status():
    tot = nz = 0
    newest = 0.0
    for d in RING_DIRS:
        try:
            for name in os.listdir(d):
                if not name.endswith(".dlf"):
                    continue
                try:
                    st = os.stat(os.path.join(d, name))
                except OSError:
                    continue
                tot += 1
                if st.st_size > 0:
                    nz += 1
                    newest = max(newest, st.st_mtime)
        except OSError:
            continue
    return {"dlf_files": tot, "dlf_nonzero": nz,
            "last_nonzero_age_s": round(time.time() - newest, 1) if newest else None}

def db_latest():
    out = {}
    try:
        c = sqlite3.connect("file:%s?mode=ro" % RFDB, uri=True, timeout=10)
        try:
            r = c.execute("select ts,rssi from phy order by ts desc limit 1").fetchone()
            if r:
                out["phy_last"] = {"ts": r[0], "rssi": r[1]}
        except Exception:
            pass
        try:
            r = c.execute("select ts,pci,earfcn,data from sib1 order by ts desc limit 1").fetchone()
            if r:
                out["sib1_last"] = {"ts": r[0], "pci": r[1], "earfcn": r[2], "data": r[3]}
        except Exception:
            pass
        try:
            r = c.execute("select ts,json from mib order by ts desc limit 1").fetchone()
            if r:
                out["mib_last"] = {"ts": r[0], "facts": r[1]}
        except Exception:
            pass
        c.close()
    except Exception:
        pass
    return out

def evts_insert(kind, data):
    c = None
    try:
        try:
            from rfdb_fleet import get_local_node_id, migrate_rfdb_node_provenance, table_has_column
        except ImportError:  # pragma: no cover - package import path
            from deck.rfdb_fleet import get_local_node_id, migrate_rfdb_node_provenance, table_has_column
        node_id = get_local_node_id()
        c = sqlite3.connect(RFDB, timeout=15)
        c.execute("PRAGMA busy_timeout=15000")
        c.execute(
            f"CREATE TABLE IF NOT EXISTS events(ts REAL,src TEXT,kind TEXT,data TEXT,"
            f"node_id TEXT NOT NULL DEFAULT '{node_id}')"
        )
        if not table_has_column(c, "events", "node_id"):
            migrate_rfdb_node_provenance(c, default_node_id=node_id)
        c.execute(
            "INSERT INTO events(ts,src,kind,data,node_id) VALUES(?,?,?,?,?)",
            (time.time(), "modem_log", kind, json.dumps(data), node_id),
        )
        c.commit()
    except Exception:
        pass
    finally:
        if c is not None:
            try:
                c.close()
            except Exception:
                pass

def open_log_writer(path=None, max_bytes=None, backup_count=None):
    return RotatingJsonlWriter(
        path or OUT,
        max_bytes=MAX_LOG_BYTES if max_bytes is None else max_bytes,
        backup_count=LOG_BACKUPS if backup_count is None else backup_count,
    )

def emit(fh, rec):
    rec["ts"] = rec.get("ts", time.time())
    if hasattr(fh, "write_record"):
        fh.write_record(rec)
    else:
        fh.write(json.dumps(rec, sort_keys=True) + "\n")
        fh.flush()

def acquire_lock(lock_path=None):
    path = LOCK if lock_path is None else lock_path
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        raise OSError(errno.ENOENT, "Lockfile directory does not exist", parent)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        lf = os.fdopen(fd, "r+")
    except Exception:
        os.close(fd)
        raise
    try:
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        lf.close()
        if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
            return None
        raise
    lf.seek(0)
    lf.truncate(0)
    lf.write(str(os.getpid()))
    lf.flush()
    return lf

def main():
    try:
        lf = acquire_lock(LOCK)
    except OSError as e:
        print("[modem_log] failed to open lockfile %s: %s" % (LOCK, e), file=sys.stderr, flush=True)
        sys.exit(1)
    if lf is None:
        print("[modem_log] another instance holds %s — exiting" % LOCK, flush=True)
        sys.exit(0)

    print("[modem_log] start pid=%d cadence=%ds out=%s" % (os.getpid(), CADENCE_S, OUT), flush=True)
    state = jload(STATE_F, {"off": {}, "cells_seen": {}})
    state.setdefault("cells_seen", {})
    fh = open_log_writer()

    emit(fh, {"type": "init", "ts": time.time(), "pid": os.getpid(),
              "cadence_s": CADENCE_S,
              "sources": ["dlf_ring(0xB0C0,0xB112)", "lte_state.json",
                          "decoded_cells.json", "phy_rssi.json", "rf.db(phy,sib1,mib)"],
              "verdict_rsrp_rsrq": "UNREACHABLE: SIM ABSENT (no camping => no "
                                   "measurementReport); no vendor 0xB112 field table; "
                                   "only offset-17 RSSI field-verified",
              "verdict_cell_ids": "REACHABLE via 0xB0C0 ext header (SIM-less)",
              "verdict_band": "REACHABLE via EARFCN band table",
              "verdict_dumpsys_telephony": "EMPTY on this build (bare mServiceState only)"})

    cycles = 0
    changes = 0
    boot_wall = time.time()
    boot_mono = time.monotonic()
    last_hb_mono = boot_mono
    cell_last_mono = {}
    for key, cs in state["cells_seen"].items():
        if isinstance(cs, dict) and not cs.get("seed"):
            last_wall = cs.get("last")
            if isinstance(last_wall, (int, float)):
                age_s = max(0.0, boot_wall - float(last_wall))
                cell_last_mono[key] = boot_mono - age_s
            else:
                cell_last_mono[key] = boot_mono
    while True:
        t0_mono = time.monotonic()
        t_wall = time.time()
        try:
            cells_new, phy = scan_ring_dirs(state)
            lt = jload(EDGE + "/lte_state.json", {}) or {}
            dec = jload(EDGE + "/decoded_cells.json", []) or []
            phyj = jload(EDGE + "/phy_rssi.json", {}) or {}
            dbl = db_latest()

            # cell set changes (reselection tracking)
            for k, e in cells_new.items():
                key = "%d:%d" % k
                if key not in state["cells_seen"]:
                    band = band_of(k[1])
                    rec = {"type": "cell_new", "pci": k[0], "earfcn": k[1],
                           "band": band, "dl_mhz": mhz_of(k[1]),
                           "ch": e["ch"], "recs": e["recs"],
                           "first_seen_t": t_wall}
                    emit(fh, rec)
                    evts_insert("modem_cell_new", rec)
                    changes += 1
                    state["cells_seen"][key] = {"last": t_wall, "recs": e["recs"],
                                                "first": t_wall}
                cs = state["cells_seen"][key]
                cs["last"] = t_wall
                cs["recs"] = cs.get("recs", 0) + e["recs"]
                cell_last_mono[key] = t0_mono
            fresh_keys = set("%d:%d" % k for k in cells_new)
            for key in list(state["cells_seen"].keys()):
                cs = state["cells_seen"][key]
                if cs.get("seed"):
                    continue        # artifact-seeded cells age out via the artifact, not here
                if key not in fresh_keys and interval_due(cell_last_mono.get(key), GONE_AFTER_S, now_mono=t0_mono):
                    pci, earfcn = key.split(":")
                    rec = {"type": "cell_gone", "pci": int(pci), "earfcn": int(earfcn),
                           "band": band_of(int(earfcn)),
                           "note": "not re-observed for >%ds" % GONE_AFTER_S}
                    emit(fh, rec)
                    evts_insert("modem_cell_gone", rec)
                    del state["cells_seen"][key]
                    cell_last_mono.pop(key, None)
                    changes += 1
            # seed cells_seen from artifacts on first run so the set is complete
            if not state["cells_seen"] and dec:
                for r in dec[-40:]:
                    if r.get("pci") is not None and r.get("earfcn") is not None:
                        state["cells_seen"]["%s:%s" % (r["pci"], r["earfcn"])] = \
                            {"last": t_wall, "recs": 0, "seed": True}

            # new SIB1 facts
            sib = dbl.get("sib1_last")
            last_sib = state.get("last_sib1_ts", 0)
            if sib and sib["ts"] > last_sib:
                try:
                    facts = json.loads(sib["data"]) if isinstance(sib["data"], str) else {}
                except Exception:
                    facts = {}
                rec = {"type": "sib1", "pci": sib["pci"], "earfcn": sib["earfcn"],
                       "cell_id": facts.get("cell_id"), "tac": facts.get("tac"),
                       "mcc": facts.get("mcc"), "mnc": facts.get("mnc"),
                       "band": band_of(sib["earfcn"]), "dl_mhz": mhz_of(sib["earfcn"])}
                emit(fh, rec)
                evts_insert("modem_sib1", rec)
                state["last_sib1_ts"] = sib["ts"]
                changes += 1

            # phy change line (only when new samples arrived)
            if phy and phy.get("n"):
                emit(fh, {"type": "phy", "n": phy["n"], "last": phy.get("last"),
                          "min": phy.get("min"), "max": phy.get("max"),
                          "median": phy.get("median"),
                          "n2_ant2": phy.get("n2"), "median2": phy.get("median2"),
                          "note": "rssi=0xB112 off17 field-verified; *2=off22 plausible"})
                changes += 1

            # serving summary: most recently seen cells from artifacts
            serving = []
            for r in sorted(lt.get("cells", []), key=lambda x: x.get("t", 0), reverse=True)[:5]:
                if r.get("pci") is None or r.get("earfcn") is None:
                    continue
                serving.append({"pci": r["pci"], "earfcn": r["earfcn"],
                                "band": band_of(r["earfcn"]), "dl_mhz": mhz_of(r["earfcn"]),
                                "age_s": round(t_wall - r.get("t", 0), 1)})
            band_usage = {}
            for k in state["cells_seen"]:
                b = band_of(int(k.split(":")[1]))
                band_usage[b or "B?"] = band_usage.get(b or "B?", 0) + 1

            emit(fh, {"type": "snapshot", "cadence_s": CADENCE_S,
                      "status": lt.get("status"), "sim": lt.get("sim"),
                      "diag_decode_ts": lt.get("diag_decode_ts"),
                      "serving": serving,
                      "cells_seen": len(state["cells_seen"]),
                      "cells_decoded_file": len(dec),
                      "band_usage": band_usage,
                      "phy_new": phy,
                      "phy_artifact": {"last_rssi": phyj.get("last_rssi"),
                                       "n": phyj.get("n"),
                                       "age_s": round(t_wall - phyj["ts"], 1) if phyj.get("ts") else None},
                      "phy_db": dbl.get("phy_last"),
                      "mib": dbl.get("mib_last"),
                      "rsrp": None, "rsrq": None,
                      "rsrp_note": "unreachable: SIM ABSENT (no camping), no vendor "
                                   "0xB112 field table; see init verdict",
                      "feed": ring_feed_status()})
        except Exception as e:
            print("[modem_log] cycle error: %r" % e, flush=True)

        # state save
        try:
            atomic_write_json(STATE_F, state)
        except Exception:
            pass

        cycles += 1
        now_hb_mono = time.monotonic()
        if interval_due(last_hb_mono, 600, now_mono=now_hb_mono):
            print("[modem_log] heartbeat pid=%d cycles=%d changes=%d cells_seen=%d"
                  % (os.getpid(), cycles, changes, len(state["cells_seen"])), flush=True)
            last_hb_mono = now_hb_mono

        time.sleep(compute_cadence_sleep(t0_mono, CADENCE_S, min_sleep_s=1.0, now_mono=time.monotonic()))

if __name__ == "__main__":
    main()
