#!/usr/bin/env python3
# lte_decode.py — DLF -> SIB1 cell facts -> rf.db cells + lte_state.json
# Parses native DLF (12B log headers), handles LOG_LTE_RRC_OTA_MSG_LOG_C (0xB0C0),
# decodes BCCH-DL-SCH SIBs with pycrate. Live data only; no fabrication.
import json, os, re, struct, subprocess, sys, threading, time
import db_util

for p in ("/root/deck/pylibs",):
    if p not in sys.path:
        sys.path.insert(0, p)

RING = "/root/deck/ld_test_ring"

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
    return (q >> 20) / 50.0 + QC_EPOCH + (q & 0xFFFFF) / 0x100000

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
    cls = getattr(sp, cls_name, None)
    if cls is None:
        return None
    for o in range(0, maxoff):
        bb = b[o:]
        if len(bb) < 3:
            continue
        try:
            v = copy.deepcopy(cls)
            v.from_aper(bytes(bb))
            val = v.get_val()
            if isinstance(val, dict) and val:
                return val
        except Exception:
            pass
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

def decode_sib(body):
    # try BCCH_DL_SCH_Message wrapper, then bare MessageType
    from pycrate_lte import RRC_DECODE
    for spec in (None, "BCCH_DL_SCH_MessageType"):
        try:
            dec = RRC_DECODE(spec) if spec else RRC_DECODE()
            top, _ = dec.from_per(body)
            return top
        except Exception:
            continue
    return None

def dl_sch_facts(msg):
    # strict APER BCCH_DL_SCH -> SIB1 / SI identity facts, else None
    try:
        v = _adec("BCCH_DL_SCH_Message", msg, 2)
        if not v:
            return None
        m = v.get("message", {})
        f = sib1_facts({"message": m})
        if f is None:
            try:
                ce = m["c1"]["systemInformation"]["criticalExtensions"]["c1"]
                if isinstance(ce, dict):
                    lst = (ce.get("systemInformation-r8", {}) or {}).get("si-MessageList", [])
                    if lst:
                        f = {"si_types": sorted(k for k in lst[0] if k.startswith("sIB"))}
            except Exception:
                pass
        return f
    except Exception:
        return None

def sib1_facts(top):
    out = {}
    try:
        ce = top["message"]["c1"]["systemInformationBlockType1"]["criticalExtensions"]
        s1 = ce.get("systemInformationBlockType1", ce)
        out["cell_id"] = s1.get("cellIdentity")
        out["tac"] = s1.get("trackingAreaCode")
        pl = s1.get("cellAccessRelatedInfo", {}).get("plmn-Identity", {}).get("plmn-IdentityList", [{}])[0]
        out["mcc"] = pl.get("mcc"); out["mnc"] = pl.get("mnc")
    except Exception:
        pass
    if not out:
        try:
            si = top["message"]["c1"]["systemInformation"]["criticalExtensions"]\
                   ["c1"]["systemInformation-r8"]["si-MessageList"]
            for item in si:
                if "sIB1" in item:
                    s1 = item["sIB1"]
                    out["cell_id"] = s1.get("cellIdentity")
                    out["tac"] = s1.get("trackingAreaCode")
                    pl = s1.get("plmn-Identity", {}).get("plmn-IdentityList", [{}])[0]
                    out["mcc"] = pl.get("mcc"); out["mnc"] = pl.get("mnc")
        except Exception:
            return None
    return out or None

def load_state():
    try:
        return json.load(open(STATE_F))
    except Exception:
        return {"offsets": {}}

def save_state(st):
    tmp = STATE_F + ".tmp"
    with open(tmp, "w") as tf:
        json.dump(st, tf)
    os.replace(tmp, STATE_F)

def db_upsert_obs(ts, sim, data):
    with db_util.write_tx(RFDB) as c:
        c.execute("CREATE TABLE IF NOT EXISTS cells(ts REAL,sim TEXT,data TEXT)")
        c.execute("INSERT INTO cells VALUES(?,?,?)", (ts, sim, json.dumps(data)))

def decode_once():
    db_ok = False
    cells = {}
    n_parsed = 0
    mibs = []
    pages = 0
    try:
        st = load_state()
        new_offsets = dict(st.get("offsets", {}))
        new_sha = dict(st.get("sha", {}))
        known = {}
        try:
            with open(CELLS_F) as cf:
                for r in json.load(cf):
                    known[(r.get("pci"), r.get("earfcn"))] = r
        except Exception:
            pass
        phy_samples = []
        page_recs = 0
        sib1_rows = []
        manifest_rows = []
        for path in sorted(os.listdir(RING)):
            if not path.endswith(".dlf"):
                continue
            p = os.path.join(RING, path)
            sz = os.path.getsize(p)
            off = new_offsets.get(path, 0)
            if off >= sz:
                continue
            with open(p, "rb") as f:
                f.seek(off)
                while True:
                    h = f.read(12)
                    if len(h) < 12:
                        break
                    ln, lt = struct.unpack("<HH", h[:4])
                    if ln < 12 or ln > 65535:
                        off += 12
                        continue
                    body = f.read(ln - 12)
                    off += ln
                    if lt == LOG_PHY_SERING and len(body) >= PHY_RSSI_OFF + 1:
                        q = struct.unpack("<Q", h[4:12])[0]
                        rssi = body[PHY_RSSI_OFF] - 256 if body[PHY_RSSI_OFF] >= 128 else body[PHY_RSSI_OFF]
                        if -140 <= rssi <= -20:
                            phy_samples.append((qc_ts(q), rssi))
                            if len(phy_samples) > 6000:
                                del phy_samples[:4000]
                    if lt == LOG_PCCH_V9:
                        v = _adec("PCCH_Message", body, 2)
                        if v:
                            pages += 1
                            page_recs += page_count(v)
                    if lt == LOG_RRC_OTA and len(body) == ln - 12:
                        pr = parse_ext(body)
                        if pr:
                            phy, freq, sfn, chtype, msg = pr
                            rec = {"pci": phy, "earfcn": freq, "src": "diag",
                                   "ch": CH_NAMES.get(chtype, hex(chtype)),
                                   "t": time.time()}
                            if msg:
                                # chtype unreliable in v0 logs; strict APER class-tries
                                v = _adec("BCCH_BCH_Message", msg, 2)
                                if v:
                                    mfp = mib_facts(v)
                                    if mfp:
                                        mibs.append((qc_ts(struct.unpack("<Q", h[4:12])[0]), mfp))
                                else:
                                    v = _adec("PCCH_Message", msg, 2)
                                    if v:
                                        pages += 1
                                        page_recs += page_count(v)
                                    else:
                                        f2 = dl_sch_facts(msg)
                                        if f2:
                                            rec.update(f2)
                                            if f2.get("cell_id") is not None:
                                                sib1_rows.append((time.time(), phy, freq, json.dumps(f2)))
                            cells[(phy, freq)] = rec
                            n_parsed += 1
            new_offsets[path] = off
            if off >= sz and new_sha.get(path) != sz:
                import hashlib
                with open(p, "rb") as hf:
                    hsh = hashlib.sha256(hf.read()).hexdigest()[:32]
                manifest_rows.append((path, sz, hsh, time.time()))
                new_sha[path] = sz
        if n_parsed > 0:
            known.update(cells)
        cells = known
        phy_batch = []
        phy_step = 1
        if phy_samples:
            phy_step = max(1, len(phy_samples) // 240)
            phy_batch = phy_samples[::phy_step][-240:]
        mib_batch = [(t, json.dumps(f)) for t, f in mibs[-40:]]
        latest = sorted(cells.values(), key=lambda r: r["t"], reverse=True)[:40] if cells else []

        if sib1_rows or manifest_rows or phy_batch or mib_batch or pages or latest:
            with db_util.write_tx(RFDB) as c:
                if sib1_rows:
                    c.execute("CREATE TABLE IF NOT EXISTS sib1(ts REAL,pci INTEGER,earfcn INTEGER,data TEXT)")
                    c.executemany("INSERT INTO sib1 VALUES(?,?,?,?)", sib1_rows)
                if manifest_rows:
                    c.execute("CREATE TABLE IF NOT EXISTS ring_manifest"
                              "(path TEXT PRIMARY KEY,size INTEGER,sha TEXT,ts REAL)")
                    c.executemany("INSERT OR REPLACE INTO ring_manifest VALUES(?,?,?,?)", manifest_rows)
                if phy_batch:
                    c.execute("CREATE TABLE IF NOT EXISTS phy(ts REAL,rssi INTEGER)")
                    c.executemany("INSERT INTO phy VALUES(?,?)", phy_batch)
                if mib_batch:
                    c.execute("CREATE TABLE IF NOT EXISTS mib(ts REAL,json TEXT)")
                    c.executemany("INSERT INTO mib VALUES(?,?)", mib_batch)
                if pages:
                    c.execute("CREATE TABLE IF NOT EXISTS paging(ts REAL,n INTEGER,recs INTEGER)")
                    c.execute("INSERT INTO paging VALUES(?,?,?)", (time.time(), pages, page_recs))
                if latest:
                    c.execute("CREATE TABLE IF NOT EXISTS cells(ts REAL,sim TEXT,data TEXT)")
                    c.execute("INSERT INTO cells VALUES(?,?,?)", (time.time(), "ABSENT", json.dumps(latest)))

        # Only persist offsets and sidecar files after DB commit succeeds
        st["offsets"] = new_offsets
        if new_sha:
            st["sha"] = new_sha
        if phy_samples:
            try:
                st["qc_offset"] = round(
                    phy_samples[-1][0] - os.path.getmtime(
                        os.path.join(RING, sorted(os.listdir(RING))[-1])), 1)
            except Exception:
                pass
            tail = phy_samples[::phy_step][-180:]
            tmp = PHY_F + ".tmp"
            with open(tmp, "w") as tf:
                json.dump({"ts": time.time(), "vals": [v for _, v in tail],
                           "last_rssi": phy_samples[-1][1],
                           "n": len(phy_samples)}, tf)
            os.replace(tmp, PHY_F)
        if mibs:
            fp = mibs[-1][1]
            tmp = MIB_F + ".tmp"
            with open(tmp, "w") as tf:
                json.dump({"ts": time.time(), "last": fp,
                           "fps": [f for _, f in mibs][-20:]}, tf)
            os.replace(tmp, MIB_F)
            for r in known.values():
                r["mib"] = fp
                r["mib_t"] = mibs[-1][0]
        if pages:
            tmp = PAGE_F + ".tmp"
            with open(tmp, "w") as tf:
                json.dump({"ts": time.time(), "pages": pages, "recs": page_recs}, tf)
            os.replace(tmp, PAGE_F)
            for r in known.values():
                r["paging_win"] = pages
                r["paging_recs"] = page_recs
        try:
            tmp = CELLS_F + ".tmp"
            with open(tmp, "w") as tf:
                json.dump(list(known.values())[-200:], tf)
            os.replace(tmp, CELLS_F)
        except Exception:
            pass
        save_state(st)
        db_ok = True
    except Exception as e:
        st = None
        cells = {}
        n_parsed = -1
        mibs = []
        pages = 0
        print("decode_err", repr(e), file=sys.stderr, flush=True)
    if not db_ok:
        print(json.dumps({"rrc_parsed": n_parsed, "cells": len(cells),
                          "mibs": len(mibs), "pages": pages}))
        return
    if cells:
        latest = sorted(cells.values(), key=lambda r: r["t"], reverse=True)[:40]
        upd = {"state": "DIAG_SIB_LIVE", "sim": "ABSENT", "cells": latest,
               "ts": time.strftime("%FT%T%z"), "rrc_logs_total": n_parsed,
               "mib_obs": len(mibs), "paging_win": pages,
               "diag_decode_ts": time.time()}
    else:
        upd = {"state": "DIAG_SILENT", "cells": [],
               "ts": time.strftime("%FT%T%z"), "rrc_logs_total": n_parsed,
               "diag_decode_ts": time.time()}
    # merge into lte_state.json written by lte_watch; do not clobber its fields
    ls = {}
    try:
        with open(LTE_STATE) as lf:
            ls = json.load(lf)
    except Exception:
        pass
    if ls.get("diag_decode_ts", 0) and n_parsed == 0 and not mibs and not pages:
        pass  # nothing new decoded; keep prior decoded fields
    else:
        ls.update(upd)
    tmp = LTE_STATE + ".tmp"
    with open(tmp, "w") as tf:
        json.dump(ls, tf)
    os.replace(tmp, LTE_STATE)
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
