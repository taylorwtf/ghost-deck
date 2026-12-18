#!/usr/bin/env python3
# lte_decode.py — DLF -> SIB1 cell facts -> rf.db cells + lte_state.json
# Parses native DLF (12B log headers), handles LOG_LTE_RRC_OTA_MSG_LOG_C (0xB0C0),
# decodes BCCH-DL-SCH SIBs with pycrate. Live data only; no fabrication.
import collections, hashlib, json, os, re, struct, subprocess, sys, threading, time
import sqlite3

for p in ("/root/deck/pylibs",):
    if p not in sys.path:
        sys.path.insert(0, p)

RING = "/root/deck/lte/ring"

def ensure_pycrate():
    if "/root/deck/pylibs" not in sys.path:
        sys.path.insert(0, "/root/deck/pylibs")
    try:
        from pycrate_asn1dir import RRCLTE  # noqa: F401
        return True
    except Exception:
        return False

LOG_RRC_OTA = 0xB0C0
LOG_PHY_SERING = 0xB112          # 212-byte serving/PHY measurement log
PHY_RSSI_OFF = 17                # i8 antenna-level RX level, dBm (field-verified range -127..-75)
PHY_F = "/data/adb/edge-core/phy_rssi.json"
QC_EPOCH = 315964800             # 1980-01-06

def qc_ts(q):
    return (q >> 20) / 50.0 + QC_EPOCH + (q & 0xFFFFF) / 0x100000

# Versioned 0xB0C0 channel lookup tables matching vendored QCSuper
# (deck/lte/qcsuper/src/qcsuper/modules/pcap_dump.py:L380-L450 and
#  deck/lte/qcsuper/src/qcsuper/protocol/log_types.py:L52-L94).
LTE_UL_DCCH_NB = 52
_CH_NB = {
    45: "BCCH_BCH_NB",
    46: "BCCH_DL_SCH_NB",
    47: "PCCH_NB",
    48: "DL_CCCH_NB",
    49: "DL_DCCH_NB",
    50: "UL_CCCH_NB",
    52: "UL_DCCH_NB",
}
_CH_V9 = {
    8: "BCCH_BCH",
    9: "BCCH_DL_SCH",
    10: "MCCH",
    11: "PCCH",
    12: "DL_CCCH",
    13: "DL_DCCH",
    14: "UL_CCCH",
    15: "UL_DCCH",
}
_CH_V0 = {
    1: "BCCH_BCH",
    2: "BCCH_DL_SCH",
    3: "MCCH",
    4: "PCCH",
    5: "DL_CCCH",
    6: "DL_DCCH",
    7: "UL_CCCH",
    8: "UL_DCCH",
}
_CH_V14 = {
    1: "BCCH_BCH",
    2: "BCCH_DL_SCH",
    4: "MCCH",
    5: "PCCH",
    6: "DL_CCCH",
    7: "DL_DCCH",
    8: "UL_CCCH",
    9: "UL_DCCH",
}
_CH_V19 = {
    1: "BCCH_BCH",
    3: "BCCH_DL_SCH",
    6: "MCCH",
    7: "PCCH",
    8: "DL_CCCH",
    9: "DL_DCCH",
    10: "UL_CCCH",
    11: "UL_DCCH",
}


def resolve_channel(ext_header_ver, chtype):
    if chtype in (254, 255):
        return None
    if LTE_UL_DCCH_NB < chtype <= LTE_UL_DCCH_NB + 9:
        chtype -= 9
    tbl = dict(_CH_NB)
    tbl.update(_CH_V9)
    if ext_header_ver in (14, 15, 16, 20, 24, 25):
        tbl.update(_CH_V14)
    elif ext_header_ver == 19 or ext_header_ver >= 26:
        tbl.update(_CH_V19)
    elif ext_header_ver not in (9, 12):
        tbl.update(_CH_V0)
    return tbl.get(chtype)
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

def _adec(cls_name, b):
    sp = _rrc_spec()
    if not sp or not b:
        return None
    v = _rrc_cache.get(cls_name)
    if v is None:
        cls = getattr(sp, cls_name, None)
        if cls is None:
            return None
        v = copy.deepcopy(cls)
        _rrc_cache[cls_name] = v
    try:
        v.reset_val()
        v.from_uper(bytes(b))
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
        recs = (
            p.get("pagingRecordList")
            or p.get("paging-RecordList")
            or (p.get("nonCriticalExtension") or {}).get("paging-RecordList")
            or []
        )
        return len(recs)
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
    if len(payload) < off + hsz:
        return None
    if struct.unpack_from("<H", payload, off + hsz - 2)[0] != len(payload) - (off + hsz):
        hs = "<" + fmt + "HB4xH"
        hsz = struct.calcsize(hs)
    if len(payload) < off + hsz:
        return None
    freq, sfn, chtype, ln = struct.unpack_from(hs, payload, off)
    body = payload[off + hsz: off + hsz + ln]
    return ev, phy, freq, sfn, chtype, body

def parse_pcch_v9(body):
    # Parse and strip Qualcomm 0xB0CB sub-header; skip unrecognized versions.
    if len(body) < 11:
        return None
    ver = body[0]
    if ver == 1:
        hsz = struct.calcsize("<BBBHHHH")
        if len(body) <= hsz:
            return None
        pdu_len = struct.unpack_from("<H", body, hsz - 2)[0]
        if pdu_len > 0 and pdu_len == len(body) - hsz:
            return body[hsz: hsz + pdu_len]
        return None
    if ver in (2, 9):
        hsz = struct.calcsize("<BBBHIHH")
        if len(body) > hsz:
            pdu_len = struct.unpack_from("<H", body, hsz - 2)[0]
            if pdu_len > 0 and pdu_len == len(body) - hsz:
                return body[hsz: hsz + pdu_len]
        if ver == 9:
            pr = parse_ext(body)
            if pr and pr[5]:
                return pr[5]
        return None
    return None

def dl_sch_facts(msg):
    # UPER BCCH_DL_SCH -> SIB1 / SI identity facts, else None
    try:
        v = _adec("BCCH_DL_SCH_Message", msg)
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
    json.dump(st, open(tmp, "w"))
    os.replace(tmp, STATE_F)

def _sha256_file(path, chunk_size=65536):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_size), b""):
            h.update(chunk)
    return h.hexdigest()[:32]

def db_upsert_obs(ts, sim, data):
    c = sqlite3.connect(RFDB, timeout=10)
    c.execute("CREATE TABLE IF NOT EXISTS cells(ts REAL,sim TEXT,data TEXT)")
    c.execute("INSERT INTO cells VALUES(?,?,?)", (ts, sim, json.dumps(data)))
    c.commit(); c.close()

def decode_once():
    try:
        st = load_state()
        known = {}
        try:
            for r in json.load(open(CELLS_F)):
                known[(r.get("pci"), r.get("earfcn"))] = r
        except Exception:
            pass
        cells = {}
        n_parsed = 0
        phy_samples = collections.deque(maxlen=6000)
        sib1_rows = []
        mibs = []
        pages = 0
        page_recs = 0
        for path in sorted(os.listdir(RING)):
            if not path.endswith(".dlf"):
                continue
            p = os.path.join(RING, path)
            sz = os.path.getsize(p)
            off = st["offsets"].get(path, 0)
            if off >= sz:
                continue
            f = open(p, "rb")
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
                if lt == LOG_PCCH_V9 and len(body) == ln - 12:
                    pcch_payload = parse_pcch_v9(body)
                    if pcch_payload:
                        v = _adec("PCCH_Message", pcch_payload)
                        if v:
                            pages += 1
                            page_recs += page_count(v)
                if lt == LOG_RRC_OTA and len(body) == ln - 12:
                    pr = parse_ext(body)
                    if pr:
                        ev, phy, freq, sfn, chtype, msg = pr
                        ch_name = resolve_channel(ev, chtype)
                        if ch_name is None:
                            continue
                        rec = dict(cells.get((phy, freq)) or known.get((phy, freq)) or {})
                        rec.update({"pci": phy, "earfcn": freq, "src": "diag",
                                    "ch": ch_name, "t": time.time()})
                        if msg:
                            if ch_name == "BCCH_BCH":
                                v = _adec("BCCH_BCH_Message", msg)
                                if v:
                                    mfp = mib_facts(v)
                                    if mfp:
                                        mibs.append((qc_ts(struct.unpack("<Q", h[4:12])[0]), phy, freq, mfp))
                            elif ch_name == "PCCH":
                                v = _adec("PCCH_Message", msg)
                                if v:
                                    pages += 1
                                    page_recs += page_count(v)
                            elif ch_name == "BCCH_DL_SCH":
                                f2 = dl_sch_facts(msg)
                                if f2:
                                    rec.update(f2)
                                    if f2.get("cell_id") is not None:
                                        sib1_rows.append(
                                            (time.time(), phy, freq, json.dumps(f2)))
                        cells[(phy, freq)] = rec
                        n_parsed += 1
            st["offsets"][path] = off
            f.close()
            if off >= sz and st.setdefault("sha", {}).get(path) != sz:
                try:
                    hsh = _sha256_file(p)
                    c2 = sqlite3.connect(RFDB, timeout=10)
                    try:
                        c2.execute("CREATE TABLE IF NOT EXISTS ring_manifest"
                                   "(path TEXT PRIMARY KEY,size INTEGER,sha TEXT,ts REAL)")
                        c2.execute("INSERT OR REPLACE INTO ring_manifest VALUES(?,?,?,?)",
                                   (path, sz, hsh, time.time()))
                        c2.commit()
                    finally:
                        c2.close()
                    st["sha"][path] = sz
                except Exception:
                    pass
        if n_parsed > 0:
            known.update(cells)
        cells = known
        if sib1_rows:
            try:
                c2 = sqlite3.connect(RFDB, timeout=10)
                try:
                    c2.execute("CREATE TABLE IF NOT EXISTS sib1(ts REAL,pci INTEGER,earfcn INTEGER,data TEXT)")
                    c2.executemany("INSERT INTO sib1 VALUES(?,?,?,?)", sib1_rows)
                    c2.commit()
                finally:
                    c2.close()
            except Exception:
                pass
        if phy_samples:
            samples = list(phy_samples)
            try:
                st["qc_offset"] = round(
                    samples[-1][0] - os.path.getmtime(
                        os.path.join(RING, sorted(os.listdir(RING))[-1])), 1)
            except Exception:
                pass
            try:
                c = sqlite3.connect(RFDB, timeout=10)
                try:
                    c.execute("CREATE TABLE IF NOT EXISTS phy(ts REAL,rssi INTEGER)")
                    step = max(1, len(samples) // 240)
                    c.executemany("INSERT INTO phy VALUES(?,?)",
                                  samples[::step][-240:])
                    c.commit()
                finally:
                    c.close()
                tail = samples[::step][-180:]
                tmp = PHY_F + ".tmp"
                with open(tmp, "w") as tf:
                    json.dump({"ts": time.time(), "vals": [v for _, v in tail],
                               "last_rssi": samples[-1][1],
                               "n": len(samples)}, tf)
                os.replace(tmp, PHY_F)
            except Exception:
                pass
        if mibs or pages:
            try:
                c = sqlite3.connect(RFDB, timeout=10)
                c.execute("CREATE TABLE IF NOT EXISTS mib(ts REAL,json TEXT)")
                c.execute("CREATE TABLE IF NOT EXISTS paging(ts REAL,n INTEGER,recs INTEGER)")
                for t, _phy, _freq, f in mibs[-40:]:
                    c.execute("INSERT INTO mib VALUES(?,?)", (t, json.dumps(f)))
                if pages:
                    c.execute("INSERT INTO paging VALUES(?,?,?)",
                              (time.time(), pages, page_recs))
                c.commit(); c.close()
            except Exception:
                pass
        if mibs:
            mib_cells = {}
            try:
                with open(MIB_F) as mf:
                    prev_mob = json.load(mf)
                if isinstance(prev_mob, dict) and isinstance(prev_mob.get("cells"), dict):
                    mib_cells.update(prev_mob["cells"])
            except Exception:
                pass
            for t, phy, freq, fp in mibs:
                mib_cells["%s:%s" % (phy, freq)] = fp
                r = known.get((phy, freq))
                if r is not None:
                    r["mib"] = fp
                    r["mib_t"] = t
            last_fp = mibs[-1][3]
            tmp = MIB_F + ".tmp"
            with open(tmp, "w") as mf:
                json.dump({"ts": time.time(), "last": last_fp,
                           "fps": [f for _, _, _, f in mibs][-20:],
                           "cells": mib_cells}, mf)
            os.replace(tmp, MIB_F)
        if pages:
            tmp = PAGE_F + ".tmp"
            json.dump({"ts": time.time(), "pages": pages, "recs": page_recs},
                      open(tmp, "w"))
            os.replace(tmp, PAGE_F)
            for r in known.values():
                r["paging_win"] = pages
                r["paging_recs"] = page_recs
        try:
            tmp = CELLS_F + ".tmp"
            json.dump(list(known.values())[-200:], open(tmp, "w"))
            os.replace(tmp, CELLS_F)
        except Exception:
            pass
        save_state(st)
    except Exception as e:
        st = None
        cells = {}
        n_parsed = -1
        mibs = []
        pages = 0
        print("decode_err", e, file=sys.stderr)
    if cells:
        latest = sorted(cells.values(), key=lambda r: r["t"], reverse=True)[:40]
        db_upsert_obs(time.time(), "ABSENT", latest)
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
        ls = json.load(open(LTE_STATE))
    except Exception:
        pass
    if ls.get("diag_decode_ts", 0) and n_parsed == 0 and not mibs and not pages:
        pass  # nothing new decoded; keep prior decoded fields
    else:
        ls.update(upd)
    tmp = LTE_STATE + ".tmp"
    json.dump(ls, open(tmp, "w"))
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
