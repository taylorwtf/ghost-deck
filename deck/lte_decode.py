#!/usr/bin/env python3
# lte_decode.py — DLF -> SIB1 cell facts -> rf.db cells + lte_state.json
# Parses native DLF (12B log headers), handles LOG_LTE_RRC_OTA_MSG_LOG_C (0xB0C0),
# decodes BCCH-DL-SCH SIBs with pycrate. Live data only; no fabrication.
import collections, hashlib, json, os, re, struct, subprocess, sys, threading, time
import sqlite3

for p in (os.path.dirname(os.path.abspath(__file__)), "/root/deck/pylibs"):
    if p and p not in sys.path:
        sys.path.insert(0, p)

from state_io import atomic_update_json, atomic_write_json

RINGS = ["/root/deck/lte/usb_ring", "/root/deck/lte/ring"]
RING = RINGS[-1]


def _manifest_name(ring, path):
    if os.path.basename(os.path.normpath(ring)) == "usb_ring":
        return "usb__" + path
    return path

def ensure_pycrate():
    try:
        import pycrate_lte  # noqa
        return True
    except Exception:
        pass
    import urllib.request, zipfile
    try:
        for name in ("sys.py", "pycrate-0.8.1-py2.py3-none-any.whl", "pycrate.whl"):
            try:
                data = urllib.request.urlopen(
                    "http://127.0.0.1:8099/" + name, timeout=20).read()
            except Exception:
                continue
            os.makedirs("/root/deck/pylibs", exist_ok=True)
            if name == "sys.py":
                open("/root/deck/pylibs/sys.py", "wb").write(data)
                continue
            wp = "/root/deck/pylibs/pycrate.whl"
            open(wp, "wb").write(data)
            zipfile.ZipFile(wp).extractall("/root/deck/pylibs")
            try:
                import pycrate_lte  # noqa
                return True
            except Exception:
                return False
    except Exception:
        return False
    return False

LOG_RRC_OTA = 0xB0C0
LOG_PHY_SERING = 0xB112          # 212-byte serving/PHY measurement log
PHY_RSSI_OFF = 17                # i8 antenna-level RX level, dBm (field-verified range -127..-75)
PHY_F = "/data/adb/edge-core/phy_rssi.json"
QC_EPOCH = 315964800             # 1980-01-06

def qc_ts(q):
    return (q >> 20) / 50.0 + QC_EPOCH + (q & 0xFFFFF) / (0x100000 * 50.0)

CH_BCCH_BCH, CH_BCCH_DLSCH, CH_PCCH, CH_CCCH, CH_DL_DCCH = 0x2d, 0x2e, 0x2f, 0x30, 0x31
CH_NAMES = {CH_BCCH_BCH: "BCCH_BCH", CH_BCCH_DLSCH: "BCCH_DL_SCH",
            CH_PCCH: "PCCH", CH_CCCH: "CCCH", CH_DL_DCCH: "DL_DCCH"}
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

def mib_facts(val):
    try:
        m = val["message"]
    except Exception:
        return None
    try:
        pe = m.get("partEARFCN-r17")
        pe_s = pe[1] if isinstance(pe, tuple) else pe
    except Exception:
        pe_s = None
    return {"dl_bw": m.get("dl-Bandwidth"),
            "phich": (m.get("phich-Config") or {}).get("phich-Resource"),
            "sched_br": m.get("schedulingInfoSIB1-BR-r13"),
            "siunchanged": m.get("systemInfoUnchanged-BR-r15"),
            "part_earfcn": str(pe_s)}

def page_count(val):
    try:
        p = val["message"][1][1]
    except Exception:
        try:
            p = val["message"]["c1"][1]
        except Exception:
            return 0
    try:
        return len((p.get("nonCriticalExtension") or p).get("paging-RecordList") or [])
    except Exception:
        return 0

def parse_ext(payload):
    if len(payload) < 6:
        return None
    ev, rrc_rel, rrc_ver, bearer, phy = struct.unpack_from("<BBBBH", payload, 0)
    off = 6
    if ev >= 25:
        if len(payload) < 8:
            return None
        ev, rrc_rel, rrc_ver, nc_rel, bearer, phy = struct.unpack_from("<BBBHBH", payload, 0)
        off = 8
    fmt = "H" if ev < 8 else "I"
    hs = "<" + fmt + "HBH"
    hsz = struct.calcsize(hs)
    if len(payload) < off + hsz + 2:
        return None
    if struct.unpack_from("<H", payload, off + hsz - 2)[0] == len(payload) - (off + hsz):
        pass
    else:
        hs = "<" + fmt + "HB4xH"
        hsz = struct.calcsize(hs)
    if len(payload) < off + hsz:
        return None
    freq, sfn, chtype, ln = struct.unpack_from(hs, payload, off)
    body = payload[off + hsz: off + hsz + ln]
    return phy, freq, sfn, chtype, body

def _choice_get(obj, key):
    if isinstance(obj, tuple) and len(obj) == 2:
        return obj[1] if obj[0] == key else None
    if isinstance(obj, dict):
        return obj.get(key)
    return None

def _bitstr_val(v):
    if isinstance(v, tuple) and len(v) == 2 and isinstance(v[0], int) and isinstance(v[1], int):
        return v[0]
    return v

def _extract_sib1_fields(s1):
    if not isinstance(s1, dict):
        return None
    if "criticalExtensions" in s1:
        ce = s1["criticalExtensions"]
        s1 = _choice_get(ce, "systemInformationBlockType1") or (ce if isinstance(ce, dict) else s1)
    if not isinstance(s1, dict):
        return None
    cari = s1.get("cellAccessRelatedInfo")
    if not isinstance(cari, dict):
        cari = {}
    cell_id = _bitstr_val(cari["cellIdentity"] if "cellIdentity" in cari else s1.get("cellIdentity"))
    tac = _bitstr_val(cari["trackingAreaCode"] if "trackingAreaCode" in cari else s1.get("trackingAreaCode"))
    plmn_list = cari.get("plmn-IdentityList")
    if not isinstance(plmn_list, list):
        pl_wrap = cari.get("plmn-Identity") or s1.get("plmn-Identity")
        plmn_list = pl_wrap.get("plmn-IdentityList") if isinstance(pl_wrap, dict) else None
    pl = {}
    if isinstance(plmn_list, list) and plmn_list:
        first = plmn_list[0]
        if isinstance(first, dict):
            inner = first.get("plmn-Identity")
            pl = inner if isinstance(inner, dict) else first
    out = {
        "cell_id": cell_id,
        "tac": tac,
        "mcc": pl.get("mcc"),
        "mnc": pl.get("mnc"),
    }
    if any(v is not None for v in out.values()):
        return out
    return None

def _si_items_from_c1(c1):
    si = _choice_get(c1, "systemInformation")
    if not isinstance(si, dict):
        return []
    ce = si.get("criticalExtensions")
    r8 = _choice_get(ce, "systemInformation-r8")
    if r8 is None:
        r8 = _choice_get(_choice_get(ce, "c1"), "systemInformation-r8")
    if not isinstance(r8, dict):
        return []
    items = r8.get("sib-TypeAndInfo")
    if not isinstance(items, list):
        items = r8.get("si-MessageList")
    return items if isinstance(items, list) else []

def _dl_sch_facts_from_val(v):
    if not isinstance(v, dict):
        return None
    f = sib1_facts(v)
    if f is not None:
        return f
    try:
        c1 = _choice_get(v.get("message"), "c1")
        items = _si_items_from_c1(c1)
        si_types = []
        for item in items:
            if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], str):
                if item[0].lower().startswith("sib"):
                    si_types.append(item[0])
            elif isinstance(item, dict):
                si_types.extend(k for k in item if isinstance(k, str) and k.lower().startswith("sib"))
        if si_types:
            return {"si_types": sorted(set(si_types))}
    except Exception:
        pass
    return None

def dl_sch_facts(msg):
    # strict UPER BCCH_DL_SCH -> SIB1 / SI identity facts, else None
    try:
        v = _adec("BCCH_DL_SCH_Message", msg, 2)
        if not v:
            return None
        return _dl_sch_facts_from_val(v)
    except Exception:
        return None

def sib1_facts(top):
    if not isinstance(top, dict):
        return None
    try:
        c1 = _choice_get(top.get("message"), "c1")
        s1 = _choice_get(c1, "systemInformationBlockType1")
        out = _extract_sib1_fields(s1)
        if out:
            return out
    except Exception:
        pass
    try:
        c1 = _choice_get(top.get("message"), "c1")
        for item in _si_items_from_c1(c1):
            s1 = _choice_get(item, "sib1") or _choice_get(item, "sIB1")
            out = _extract_sib1_fields(s1)
            if out:
                return out
    except Exception:
        return None
    return None

def load_state():
    try:
        with open(STATE_F, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {"offsets": {}}

def save_state(st):
    atomic_write_json(STATE_F, st)

_sha_cache = {}

def _parse_quiesce_s(default=180.0):
    raw = os.environ.get("LTE_MANIFEST_QUIESCE_S", "").strip()
    if not raw:
        return float(default)
    try:
        val = float(raw)
        return val if val >= 0.0 else float(default)
    except ValueError:
        return float(default)

MANIFEST_QUIESCE_S = _parse_quiesce_s()

def _sha256_file(path, chunk_size=65536):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_size), b""):
            h.update(chunk)
    return h.hexdigest()[:32]

def _apply_sha_cache_updates(sha_cache, pending_sha_cache):
    for key, val in pending_sha_cache.items():
        if val is None:
            sha_cache.pop(key, None)
        else:
            sha_cache[key] = val

def scan_ring_dlf_files(
    rings,
    st,
    sha_cache,
    *,
    key_fn,
    manifest_name_fn=_manifest_name,
    sha256_file_fn=_sha256_file,
    adec_fn=_adec,
    dl_sch_facts_fn=dl_sch_facts,
    quiesce_s=None,
    now_fn=time.time,
):
    """Tail DLF ring files with short-read guarding and deferred ring_manifest sealing.

    Returns a dict of decoded observations and staged state updates:
    - cells, n_parsed, phy_samples, mibs, pages, page_recs, sib1_rows
    - manifest_rows, manifest_shas, pending_offsets, pending_sha_cache
    """
    if quiesce_s is None:
        quiesce_s = MANIFEST_QUIESCE_S
    now = now_fn()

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
    pending_sha_cache = {}

    ring_entries = []
    newest_per_ring = {}
    present_keys = set()
    for ring in rings:
        try:
            entries = sorted(os.listdir(ring))
        except OSError:
            continue
        for path in entries:
            present_keys.add(key_fn(ring, path))
            if not path.endswith(".dlf"):
                continue
            p = os.path.join(ring, path)
            try:
                st_stat = os.stat(p)
            except OSError:
                continue
            order_key = (st_stat.st_mtime_ns, path)
            prev_newest = newest_per_ring.get(ring)
            if prev_newest is None or order_key > prev_newest:
                newest_per_ring[ring] = order_key
            ring_entries.append((ring, path, p, st_stat, order_key))

    for k in list(sha_cache):
        if k not in present_keys:
            del sha_cache[k]

    offsets = st.get("offsets", {})
    sealed_shas = st.get("sha", {})

    for ring, path, p, st_stat, order_key in ring_entries:
        sz = st_stat.st_size
        if sz <= 0:
            continue
        ino = st_stat.st_ino
        cache_key = key_fn(ring, path)
        off = offsets.get(cache_key, 0)
        has_newer_sibling = newest_per_ring.get(ring) != order_key
        is_sealed = has_newer_sibling or ((now - st_stat.st_mtime) >= quiesce_s)

        if off >= sz:
            if is_sealed and sealed_shas.get(cache_key) != sz:
                try:
                    cached = sha_cache.get(cache_key)
                    if cached is not None and cached[0] == ino and cached[1] == sz and off == sz:
                        hsh = cached[2].copy().hexdigest()[:32]
                    else:
                        hsh = sha256_file_fn(p)
                    manifest_rows.append((manifest_name_fn(ring, path), sz, hsh, now_fn()))
                    manifest_shas[cache_key] = sz
                except Exception:
                    pass
            continue

        if off == 0:
            hasher = hashlib.sha256()
            hashed_off = 0
        else:
            cached = sha_cache.get(cache_key)
            if cached is not None and cached[0] == ino and cached[1] == off:
                hasher = cached[2].copy()
                hashed_off = off
            else:
                hasher = None
                hashed_off = -1

        with open(p, "rb") as f:
            f.seek(off)
            while True:
                h = f.read(12)
                if len(h) < 12:
                    break
                ln, lt = struct.unpack("<HH", h[:4])
                if ln < 12 or ln > 65535:
                    if hasher is not None:
                        hasher.update(h)
                        hashed_off += len(h)
                    off += 12
                    continue
                body = f.read(ln - 12)
                if len(body) < ln - 12:
                    break
                if hasher is not None:
                    hasher.update(h)
                    hasher.update(body)
                    hashed_off += ln
                off += ln
                if lt == LOG_PHY_SERING and len(body) >= PHY_RSSI_OFF + 1:
                    q = struct.unpack("<Q", h[4:12])[0]
                    rssi = body[PHY_RSSI_OFF] - 256 if body[PHY_RSSI_OFF] >= 128 else body[PHY_RSSI_OFF]
                    if -140 <= rssi <= -20:
                        phy_samples.append((qc_ts(q), rssi))
                if lt == LOG_PCCH_V9:
                    v = adec_fn("PCCH_Message", body, 2)
                    if v:
                        pages += 1
                        page_recs += page_count(v)
                if lt == LOG_RRC_OTA:
                    pr = parse_ext(body)
                    if pr:
                        phy, freq, sfn, chtype, msg = pr
                        ev = body[0]
                        rec = {"pci": phy, "earfcn": freq, "src": "diag",
                               "ch": CH_NAMES.get(chtype, hex(chtype)),
                               "t": now_fn()}
                        if msg:
                            if ev > 0 and chtype in CH_NAMES:
                                if chtype == CH_BCCH_BCH:
                                    v = adec_fn("BCCH_BCH_Message", msg, 2)
                                    if v:
                                        mfp = mib_facts(v)
                                        if mfp:
                                            mibs.append((qc_ts(struct.unpack("<Q", h[4:12])[0]), mfp))
                                elif chtype == CH_PCCH:
                                    v = adec_fn("PCCH_Message", msg, 2)
                                    if v:
                                        pages += 1
                                        page_recs += page_count(v)
                                elif chtype == CH_BCCH_DLSCH:
                                    f2 = dl_sch_facts_fn(msg)
                                    if f2:
                                        rec.update(f2)
                                        if f2.get("cell_id") is not None:
                                            sib1_rows.append((now_fn(), phy, freq, json.dumps(f2)))
                            else:
                                # chtype unreliable in v0 logs or unknown; strict UPER class-tries
                                v = adec_fn("BCCH_BCH_Message", msg, 2)
                                if v:
                                    mfp = mib_facts(v)
                                    if mfp:
                                        mibs.append((qc_ts(struct.unpack("<Q", h[4:12])[0]), mfp))
                                else:
                                    v = adec_fn("PCCH_Message", msg, 2)
                                    if v:
                                        pages += 1
                                        page_recs += page_count(v)
                                    else:
                                        f2 = dl_sch_facts_fn(msg)
                                        if f2:
                                            rec.update(f2)
                                            if f2.get("cell_id") is not None:
                                                sib1_rows.append((now_fn(), phy, freq, json.dumps(f2)))
                        cells[(phy, freq)] = rec
                        n_parsed += 1

        if hasher is not None:
            pending_sha_cache[cache_key] = (ino, hashed_off, hasher)
        else:
            pending_sha_cache[cache_key] = None
        pending_offsets[cache_key] = off

        if is_sealed and sealed_shas.get(cache_key) != sz:
            try:
                if hasher is not None and hashed_off == sz and off == sz:
                    hsh = hasher.copy().hexdigest()[:32]
                else:
                    hsh = sha256_file_fn(p)
                manifest_rows.append((manifest_name_fn(ring, path), sz, hsh, now_fn()))
                manifest_shas[cache_key] = sz
                if off < sz:
                    pending_offsets[cache_key] = sz
                    pending_sha_cache[cache_key] = None
            except Exception:
                pass

    return {
        "cells": cells,
        "n_parsed": n_parsed,
        "phy_samples": phy_samples,
        "mibs": mibs,
        "pages": pages,
        "page_recs": page_recs,
        "sib1_rows": sib1_rows,
        "manifest_rows": manifest_rows,
        "manifest_shas": manifest_shas,
        "pending_offsets": pending_offsets,
        "pending_sha_cache": pending_sha_cache,
    }

_RFDB_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS sib1(ts REAL,pci INTEGER,earfcn INTEGER,data TEXT)",
    "CREATE TABLE IF NOT EXISTS ring_manifest(path TEXT PRIMARY KEY,size INTEGER,sha TEXT,ts REAL)",
    "CREATE TABLE IF NOT EXISTS phy(ts REAL,rssi INTEGER)",
    "CREATE TABLE IF NOT EXISTS mib(ts REAL,json TEXT)",
    "CREATE TABLE IF NOT EXISTS paging(ts REAL,n INTEGER,recs INTEGER)",
    "CREATE TABLE IF NOT EXISTS cells(ts REAL,sim TEXT,data TEXT)",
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

def _flush_rfdb(sib1_rows=(), manifest_rows=(), phy_rows=(),
                mib_rows=(), paging_rows=(), cells_rows=()):
    batches = (
        ("INSERT INTO sib1 VALUES(?,?,?,?)", sib1_rows),
        ("INSERT OR REPLACE INTO ring_manifest VALUES(?,?,?,?)", manifest_rows),
        ("INSERT INTO phy VALUES(?,?)", phy_rows),
        ("INSERT INTO mib VALUES(?,?)", mib_rows),
        ("INSERT INTO paging VALUES(?,?,?)", paging_rows),
        ("INSERT INTO cells VALUES(?,?,?)", cells_rows),
    )
    if not any(rows for _, rows in batches):
        return False
    c = _open_rfdb()
    try:
        c.execute("BEGIN IMMEDIATE")
        for ddl in _RFDB_SCHEMA:
            c.execute(ddl)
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

def db_upsert_obs(ts, sim, data):
    _flush_rfdb(cells_rows=[(ts, sim, json.dumps(data))])

def decode_once():
    latest = []
    try:
        st = load_state()
        known = {}
        try:
            with open(CELLS_F, "r", encoding="utf-8") as fh:
                for r in json.load(fh):
                    known[(r.get("pci"), r.get("earfcn"))] = r
        except Exception:
            pass
        scan = scan_ring_dlf_files(
            RINGS,
            st,
            _sha_cache,
            key_fn=lambda ring, path: ring + ":" + path,
            sha256_file_fn=_sha256_file,
            adec_fn=_adec,
            dl_sch_facts_fn=dl_sch_facts,
            quiesce_s=MANIFEST_QUIESCE_S,
        )
        cells = scan["cells"]
        n_parsed = scan["n_parsed"]
        phy_samples = scan["phy_samples"]
        mibs = scan["mibs"]
        pages = scan["pages"]
        page_recs = scan["page_recs"]
        sib1_rows = scan["sib1_rows"]
        manifest_rows = scan["manifest_rows"]
        manifest_shas = scan["manifest_shas"]
        pending_offsets = scan["pending_offsets"]
        pending_sha_cache = scan["pending_sha_cache"]
        phy_rows = []
        mib_rows = []
        paging_rows = []
        cells_rows = []
        if n_parsed > 0:
            known.update(cells)
        cells = known
        if phy_samples:
            samples = list(phy_samples)
            try:
                st["qc_offset"] = round(
                    samples[-1][0] - os.path.getmtime(
                        os.path.join(RING, sorted(os.listdir(RING))[-1])), 1)
            except Exception:
                pass
            step = max(1, len(samples) // 240)
            phy_rows = samples[::step][-240:]
            try:
                tail = samples[::step][-180:]
                atomic_write_json(PHY_F, {"ts": time.time(), "vals": [v for _, v in tail],
                                          "last_rssi": samples[-1][1],
                                          "n": len(samples)})
            except Exception:
                pass
        if mibs:
            mib_rows = [(t, json.dumps(f)) for t, f in mibs[-40:]]
            fp = mibs[-1][1]
            atomic_write_json(MIB_F, {"ts": time.time(), "last": fp,
                                      "fps": [f for _, f in mibs][-20:]})
            for r in known.values():
                r["mib"] = fp
                r["mib_t"] = mibs[-1][0]
        if pages:
            paging_rows = [(time.time(), pages, page_recs)]
            atomic_write_json(PAGE_F, {"ts": time.time(), "pages": pages, "recs": page_recs})
            for r in known.values():
                r["paging_win"] = pages
                r["paging_recs"] = page_recs
        try:
            atomic_write_json(CELLS_F, list(known.values())[-200:])
        except Exception:
            pass
        if cells:
            latest = sorted(cells.values(), key=lambda r: r["t"], reverse=True)[:40]
            cells_rows = [(time.time(), "ABSENT", json.dumps(latest))]
        try:
            flushed = _flush_rfdb(sib1_rows=sib1_rows, manifest_rows=manifest_rows,
                                  phy_rows=phy_rows, mib_rows=mib_rows,
                                  paging_rows=paging_rows, cells_rows=cells_rows)
            st["offsets"].update(pending_offsets)
            _apply_sha_cache_updates(_sha_cache, pending_sha_cache)
            if flushed and manifest_shas:
                st.setdefault("sha", {}).update(manifest_shas)
        except Exception as e:
            print("db_err", e, file=sys.stderr)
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
