#!/usr/bin/env python3
# lte_decode.py — DLF -> SIB1 cell facts -> rf.db cells + lte_state.json
# Parses native DLF (12B log headers), handles LOG_LTE_RRC_OTA_MSG_LOG_C (0xB0C0),
# decodes BCCH-DL-SCH SIBs with pycrate. Live data only; no fabrication.
import collections, hashlib, json, os, re, struct, subprocess, sys, threading, time
import sqlite3

for p in ("/root/deck/pylibs", os.path.dirname(os.path.abspath(__file__))):
    if p not in sys.path:
        sys.path.insert(0, p)

import lte_decode as _lte_decode
try:
    from state_io import atomic_update_json, file_flock, ring_lock_path
    from rfdb_fleet import (
        DEFAULT_NODE_ID,
        get_local_node_id,
        migrate_rfdb_node_provenance,
    )
except ImportError:  # pragma: no cover - package import path
    from deck.state_io import atomic_update_json, file_flock, ring_lock_path
    from deck.rfdb_fleet import (
        DEFAULT_NODE_ID,
        get_local_node_id,
        migrate_rfdb_node_provenance,
    )

RING = "/root/deck/ld_test_ring"
RING_LOCK = None


def _ring_lock_path():
    return ring_lock_path(RING, RING_LOCK)

ensure_pycrate = _lte_decode.ensure_pycrate

LOG_RRC_OTA = 0xB0C0
LOG_PHY_SERING = 0xB112          # 212-byte serving/PHY measurement log
PHY_RSSI_OFF = 17                # i8 antenna-level RX level, dBm (field-verified range -127..-75)
PHY_F = "/data/adb/edge-core/phy_rssi.json"
QC_EPOCH = 315964800             # 1980-01-06
GPS_UTC_LEAP_SECONDS = _lte_decode.GPS_UTC_LEAP_SECONDS
get_gps_utc_leap_seconds = _lte_decode.get_gps_utc_leap_seconds

qc_ts = _lte_decode.qc_ts

CH_BCCH_BCH = _lte_decode.CH_BCCH_BCH
CH_BCCH_DLSCH = _lte_decode.CH_BCCH_DLSCH
CH_PCCH = _lte_decode.CH_PCCH
CH_CCCH = _lte_decode.CH_CCCH
CH_DL_DCCH = _lte_decode.CH_DL_DCCH
CH_NAMES = _lte_decode.CH_NAMES
resolve_lte_channel = _lte_decode.resolve_lte_channel
dispatch_rrc_ota = _lte_decode.dispatch_rrc_ota
RFDB = "/root/deck/rf.db"
LTE_STATE = "/data/adb/edge-core/lte_state.json"
STATE_F = "/data/adb/edge-core/decode_state.json"
CELLS_F = "/data/adb/edge-core/decoded_cells.json"
MIB_F = "/data/adb/edge-core/mib_obs.json"
PAGE_F = "/data/adb/edge-core/paging_obs.json"
LOG_PCCH_V9 = 0xB0CB

import copy
_rspec = None
_rrc_cache = {}
def _rrc_spec():
    global _rspec
    if _rspec is None:
        try:
            from pycrate_asn1dir import RRCLTE as _R
            _rspec = _R.EUTRA_RRC_Definitions()
        except Exception:
            _rspec = False
    return _rspec

def _adec(cls_name, b, maxoff=3):
    sp = _rrc_spec()
    if not sp:
        return None
    v = _rrc_cache.get(cls_name)
    if v is None:
        cls = getattr(sp, cls_name, None)
        if cls is None:
            return None
        v = copy.deepcopy(cls)
        _rrc_cache[cls_name] = v
    for o in range(0, maxoff):
        bb = b[o:]
        if len(bb) < 3:
            continue
        try:
            v.reset_val()
            v.from_uper(bytes(bb))
            val = v.get_val()
            if isinstance(val, dict) and val:
                return val
        except Exception:
            pass
        finally:
            v.reset_val()
    return None

mib_facts = _lte_decode.mib_facts
page_count = _lte_decode.page_count
parse_ext = _lte_decode.parse_ext
sib1_facts = _lte_decode.sib1_facts
_dl_sch_facts_from_val = _lte_decode._dl_sch_facts_from_val

def dl_sch_facts(msg):
    # strict UPER BCCH_DL_SCH -> SIB1 / SI identity facts, else None
    try:
        v = _adec("BCCH_DL_SCH_Message", msg, 2)
        if not v:
            return None
        return _dl_sch_facts_from_val(v)
    except Exception:
        return None

def load_state():
    try:
        with open(STATE_F) as sf:
            return json.load(sf)
    except Exception:
        return {"offsets": {}}

def save_state(st):
    tmp = STATE_F + ".tmp"
    with open(tmp, "w") as sf:
        json.dump(st, sf)
    os.replace(tmp, STATE_F)

_sha_cache = {}
_sha256_file = _lte_decode._sha256_file

_RFDB_SCHEMA = (
    f"CREATE TABLE IF NOT EXISTS sib1(ts REAL,pci INTEGER,earfcn INTEGER,data TEXT,node_id TEXT NOT NULL DEFAULT '{DEFAULT_NODE_ID}')",
    f"CREATE TABLE IF NOT EXISTS ring_manifest(path TEXT,size INTEGER,sha TEXT,ts REAL,node_id TEXT NOT NULL DEFAULT '{DEFAULT_NODE_ID}',PRIMARY KEY(node_id,path))",
    "CREATE INDEX IF NOT EXISTS idx_ring_manifest_ts ON ring_manifest(ts)",
    f"CREATE TABLE IF NOT EXISTS phy(ts REAL,rssi INTEGER,node_id TEXT NOT NULL DEFAULT '{DEFAULT_NODE_ID}')",
    f"CREATE TABLE IF NOT EXISTS mib(ts REAL,json TEXT,node_id TEXT NOT NULL DEFAULT '{DEFAULT_NODE_ID}')",
    f"CREATE TABLE IF NOT EXISTS paging(ts REAL,n INTEGER,recs INTEGER,node_id TEXT NOT NULL DEFAULT '{DEFAULT_NODE_ID}')",
    f"CREATE TABLE IF NOT EXISTS cells(ts REAL,sim TEXT,data TEXT,node_id TEXT NOT NULL DEFAULT '{DEFAULT_NODE_ID}')",
)

def _open_rfdb():
    c = sqlite3.connect(RFDB, timeout=15, isolation_level=None)
    try:
        c.execute("PRAGMA busy_timeout=15000")
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
    except Exception:
        c.close()
        raise
    return c

def _pad_node_rows(rows, expected_cols, default_node_id):
    return [
        row if len(row) >= expected_cols else tuple(row) + (default_node_id,)
        for row in rows
    ]

def _flush_rfdb(sib1_rows=(), manifest_rows=(), phy_rows=(),
                mib_rows=(), paging_rows=(), cells_rows=()):
    default_node_id = get_local_node_id()
    batches = (
        ("INSERT INTO sib1(ts,pci,earfcn,data,node_id) VALUES(?,?,?,?,?)", _pad_node_rows(sib1_rows, 5, default_node_id)),
        ("INSERT OR REPLACE INTO ring_manifest(path,size,sha,ts,node_id) VALUES(?,?,?,?,?)", _pad_node_rows(manifest_rows, 5, default_node_id)),
        ("INSERT INTO phy(ts,rssi,node_id) VALUES(?,?,?)", _pad_node_rows(phy_rows, 3, default_node_id)),
        ("INSERT INTO mib(ts,json,node_id) VALUES(?,?,?)", _pad_node_rows(mib_rows, 3, default_node_id)),
        ("INSERT INTO paging(ts,n,recs,node_id) VALUES(?,?,?,?)", _pad_node_rows(paging_rows, 4, default_node_id)),
        ("INSERT INTO cells(ts,sim,data,node_id) VALUES(?,?,?,?)", _pad_node_rows(cells_rows, 4, default_node_id)),
    )
    if not any(rows for _, rows in batches):
        return False
    c = _open_rfdb()
    try:
        c.execute("BEGIN IMMEDIATE")
        for ddl in _RFDB_SCHEMA:
            c.execute(ddl)
        migrate_rfdb_node_provenance(c, default_node_id=default_node_id)
        for sql, rows in batches:
            if rows:
                c.executemany(sql, rows)
        c.execute("COMMIT")
        return True
    except Exception:
        if c.in_transaction:
            try:
                c.execute("ROLLBACK")
            except Exception:
                pass
        raise
    finally:
        c.close()

def db_upsert_obs(ts, sim, data, node_id=None):
    _flush_rfdb(cells_rows=[(ts, sim, json.dumps(data), node_id or get_local_node_id())])

def decode_once():
    latest = []
    try:
        st = load_state()
        known = {}
        try:
            with open(CELLS_F) as cf:
                for r in json.load(cf):
                    known[(r.get("pci"), r.get("earfcn"))] = r
        except Exception:
            pass
        cells = {}
        n_parsed = 0
        phy_samples = collections.deque(maxlen=6000)
        mibs = []
        pages = 0
        page_recs = 0
        sib1_rows = []
        manifest_rows = []
        manifest_shas = {}
        pending_offsets = {}
        phy_rows = []
        mib_rows = []
        paging_rows = []
        cells_rows = []
        st.setdefault("offsets", {})
        ring_listed = False
        ring_set = set()
        if os.path.isdir(RING):
            with file_flock(_ring_lock_path(), shared=True):
                try:
                    ring_files = sorted(os.listdir(RING))
                    ring_listed = True
                except OSError:
                    ring_files = []
                if ring_listed:
                    ring_set = set(ring_files)
                    for path in ring_files:
                        if not path.endswith(".dlf"):
                            continue
                        p = os.path.join(RING, path)
                        try:
                            st_stat = os.stat(p)
                        except OSError as exc:
                            if isinstance(exc, FileNotFoundError) or not os.path.exists(p):
                                ring_set.discard(path)
                            _sha_cache.pop(path, None)
                            continue
                        sz = st_stat.st_size
                        ino = st_stat.st_ino
                        off = st["offsets"].get(path, 0)
                        if off >= sz:
                            continue
                        if off == 0:
                            hasher = hashlib.sha256()
                            hashed_off = 0
                        else:
                            cached = _sha_cache.get(path)
                            if cached is not None and cached[0] == ino and cached[1] == off:
                                hasher = cached[2].copy()
                                hashed_off = off
                            else:
                                hasher = None
                                hashed_off = -1
                        try:
                            with open(p, "rb") as f:
                                f.seek(off)
                                while True:
                                    h = f.read(12)
                                    if len(h) < 12:
                                        break
                                    if hasher is not None:
                                        hasher.update(h)
                                        hashed_off += len(h)
                                    ln, lt = struct.unpack("<HH", h[:4])
                                    if ln < 12 or ln > 65535:
                                        off += 12
                                        continue
                                    body = f.read(ln - 12)
                                    if hasher is not None:
                                        hasher.update(body)
                                        hashed_off += len(body)
                                    off += ln
                                    if lt == LOG_PHY_SERING and len(body) >= PHY_RSSI_OFF + 1:
                                        q = struct.unpack("<Q", h[4:12])[0]
                                        rssi = body[PHY_RSSI_OFF] - 256 if body[PHY_RSSI_OFF] >= 128 else body[PHY_RSSI_OFF]
                                        if -140 <= rssi <= -20:
                                            phy_samples.append((qc_ts(q), rssi))
                                    if lt == LOG_PCCH_V9:
                                        v = _adec("PCCH_Message", body, 2)
                                        if v:
                                            pages += 1
                                            page_recs += page_count(v)
                                    if lt == LOG_RRC_OTA and len(body) == ln - 12:
                                        dispatched = dispatch_rrc_ota(
                                            body,
                                            struct.unpack("<Q", h[4:12])[0],
                                            adec_fn=_adec,
                                            dl_sch_fn=dl_sch_facts,
                                        )
                                        if dispatched:
                                            if dispatched["mib"] is not None:
                                                mibs.append(dispatched["mib"])
                                            pages += dispatched["pages"]
                                            page_recs += dispatched["page_recs"]
                                            if dispatched["sib1_row"] is not None:
                                                sib1_rows.append(dispatched["sib1_row"])
                                            cells[(dispatched["phy"], dispatched["freq"])] = dispatched["rec"]
                                            n_parsed += 1
                        except OSError as exc:
                            if isinstance(exc, FileNotFoundError) or not os.path.exists(p):
                                ring_set.discard(path)
                            _sha_cache.pop(path, None)
                            continue
                        if hasher is not None:
                            _sha_cache[path] = (ino, hashed_off, hasher)
                        else:
                            _sha_cache.pop(path, None)
                        pending_offsets[path] = off
                        if off >= sz and st.setdefault("sha", {}).get(path) != sz:
                            try:
                                if hasher is not None and hashed_off == sz and off == sz:
                                    hsh = hasher.copy().hexdigest()[:32]
                                else:
                                    hsh = _sha256_file(p)
                                manifest_rows.append((path, sz, hsh, time.time()))
                                manifest_shas[path] = sz
                            except Exception:
                                pass
        if ring_listed:
            for k in list(_sha_cache):
                if k not in ring_set:
                    del _sha_cache[k]
        fresh_cells = cells
        if n_parsed > 0:
            known.update(fresh_cells)
        cells = known
        if phy_samples:
            samples = list(phy_samples)
            try:
                leap_s = get_gps_utc_leap_seconds()
                st["qc_offset"] = round(
                    samples[-1][0] - os.path.getmtime(
                        os.path.join(RING, sorted(os.listdir(RING))[-1])), 1)
                st["qc_timescale"] = "utc"
                st["qc_leap_seconds"] = leap_s
            except Exception:
                pass
            step = max(1, len(samples) // 240)
            phy_rows = samples[::step][-240:]
            try:
                tail = samples[::step][-180:]
                tmp = PHY_F + ".tmp"
                with open(tmp, "w") as out_f:
                    json.dump({"ts": time.time(), "vals": [v for _, v in tail],
                               "last_rssi": samples[-1][1],
                               "n": len(samples)}, out_f)
                os.replace(tmp, PHY_F)
            except Exception:
                pass
        if mibs:
            mib_rows = [(t, json.dumps(f)) for t, f in mibs[-40:]]
            fp = mibs[-1][1]
            tmp = MIB_F + ".tmp"
            with open(tmp, "w") as out_f:
                json.dump({"ts": time.time(), "last": fp,
                           "fps": [f for _, f in mibs][-20:]}, out_f)
            os.replace(tmp, MIB_F)
            for r in known.values():
                r["mib"] = fp
                r["mib_t"] = mibs[-1][0]
        if pages:
            paging_rows = [(time.time(), pages, page_recs)]
            tmp = PAGE_F + ".tmp"
            with open(tmp, "w") as out_f:
                json.dump({"ts": time.time(), "pages": pages, "recs": page_recs},
                          out_f)
            os.replace(tmp, PAGE_F)
            for r in known.values():
                r["paging_win"] = pages
                r["paging_recs"] = page_recs
        if n_parsed > 0 or mibs or pages or not os.path.exists(CELLS_F):
            try:
                tmp = CELLS_F + ".tmp"
                with open(tmp, "w") as out_f:
                    json.dump(list(known.values())[-200:], out_f)
                os.replace(tmp, CELLS_F)
            except Exception:
                pass
        if cells:
            latest = sorted(cells.values(), key=lambda r: r["t"], reverse=True)[:40]
        if n_parsed > 0 and fresh_cells:
            fresh_latest = sorted(fresh_cells.values(), key=lambda r: r["t"], reverse=True)[:40]
            cells_rows = [(time.time(), "ABSENT", json.dumps(fresh_latest))]
        try:
            flushed = _flush_rfdb(sib1_rows=sib1_rows, manifest_rows=manifest_rows,
                                  phy_rows=phy_rows, mib_rows=mib_rows,
                                  paging_rows=paging_rows, cells_rows=cells_rows)
            st["offsets"].update(pending_offsets)
            if flushed and manifest_shas:
                st.setdefault("sha", {}).update(manifest_shas)
        except Exception as e:
            print("db_err", e, file=sys.stderr)
        if ring_listed:
            for map_name in ("offsets", "sha"):
                mapping = st.get(map_name)
                if isinstance(mapping, dict):
                    for k in list(mapping):
                        if k not in ring_set:
                            del mapping[k]
        save_state(st)
    except Exception as e:
        st = None
        cells = {}
        latest = []
        n_parsed = -1
        mibs = []
        pages = 0
        print("decode_err", e, file=sys.stderr)
    if cells:
        upd = {"state": "DIAG_SIB_LIVE", "sim": "ABSENT", "cells": latest,
               "ts": time.strftime("%FT%T%z"), "rrc_logs_total": n_parsed,
               "mib_obs": len(mibs), "paging_win": pages,
               "diag_decode_ts": time.time()}
    else:
        upd = {"state": "DIAG_SILENT", "cells": [],
               "ts": time.strftime("%FT%T%z"), "rrc_logs_total": n_parsed,
               "diag_decode_ts": time.time()}
    # merge into lte_state.json written by lte_watch; do not clobber its fields
    def _merge_lte_state(ls):
        if not isinstance(ls, dict):
            ls = {}
        if n_parsed < 0 and (
            ls.get("diag_decode_ts", 0)
            or ls.get("state") == "DIAG_SIB_LIVE"
            or ls.get("cells")
        ):
            return ls  # decode error; keep prior live decoded fields
        if ls.get("diag_decode_ts", 0) and n_parsed == 0 and not mibs and not pages:
            return ls  # nothing new decoded; keep prior decoded fields
        ls.update(upd)
        return ls
    atomic_update_json(LTE_STATE, _merge_lte_state, default=dict)
    print(json.dumps({"rrc_parsed": n_parsed, "cells": len(cells),
                      "mibs": len(mibs), "pages": pages}))

def loop():
    print("pycrate_ready:", ensure_pycrate(), flush=True)
    while True:
        decode_once()
        time.sleep(120)

if __name__ == "__main__":
    if "--once" in sys.argv:
        ensure_pycrate()
        decode_once()
    else:
        loop()
