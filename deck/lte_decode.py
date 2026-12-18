#!/usr/bin/env python3
# lte_decode.py — DLF -> SIB1 cell facts -> rf.db cells + lte_state.json
# Parses native DLF (12B log headers), handles LOG_LTE_RRC_OTA_MSG_LOG_C (0xB0C0),
# decodes BCCH-DL-SCH SIBs with pycrate. Live data only; no fabrication.
import json, os, re, struct, subprocess, sys, threading, time
import sqlite3

for p in ("/root/deck/pylibs",):
    if p not in sys.path:
        sys.path.insert(0, p)

RING = "/root/deck/lte/ring"

def ensure_pycrate():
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

# Versioned Qualcomm LOG_LTE_RRC_OTA_MSG_LOG_C (0xB0C0) channel tables
# (aligned with vendored deck/lte/qcsuper/src/qcsuper/modules/pcap_dump.py)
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
_V14_VERSIONS = frozenset((14, 15, 16, 20, 24, 25))
_V9_ONLY_VERSIONS = frozenset((9, 12))
_LTE_UL_DCCH_NB = 52

def resolve_channel(ext_header_ver, chtype):
    if chtype in (254, 255):
        return None
    if _LTE_UL_DCCH_NB < chtype <= _LTE_UL_DCCH_NB + 9:
        chtype -= 9
    table = dict(_CH_NB)
    table.update(_CH_V9)
    if ext_header_ver in _V14_VERSIONS:
        table.update(_CH_V14)
    elif ext_header_ver == 19 or ext_header_ver >= 26:
        table.update(_CH_V19)
    elif ext_header_ver not in _V9_ONLY_VERSIONS:
        table.update(_CH_V0)
    return table.get(chtype)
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
        if len(bb) < 1:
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

def _choice(val, expected=None):
    if isinstance(val, tuple) and len(val) == 2 and isinstance(val[0], str):
        if expected is None or val[0] == expected:
            return val[0], val[1]
        return None, None
    if isinstance(val, dict):
        if expected is not None:
            if expected in val:
                return expected, val[expected]
            return None, None
        if len(val) == 1:
            k = next(iter(val))
            return k, val[k]
    return None, None

def _norm_bitstr(val):
    if isinstance(val, tuple) and len(val) == 2 and isinstance(val[0], int) and isinstance(val[1], int):
        return val[0]
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    if isinstance(val, (bytes, bytearray)):
        return int.from_bytes(val, "big")
    return None

def _norm_plmn_digits(val):
    if isinstance(val, (list, tuple)):
        try:
            return "".join(str(int(d)) for d in val)
        except Exception:
            return None
    if val is None:
        return None
    return str(val)

def page_count(val):
    if not isinstance(val, dict):
        return 0
    _, c1 = _choice(val.get("message"), "c1")
    alt, p = _choice(c1, "paging")
    if alt != "paging" or not isinstance(p, dict):
        return 0
    recs = p.get("pagingRecordList")
    return len(recs) if isinstance(recs, list) else 0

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
    if struct.unpack_from("<H", payload, off + hsz - 2)[0] == len(payload) - (off + hsz):
        pass
    else:
        hs = "<" + fmt + "HB4xH"
        hsz = struct.calcsize(hs)
    if len(payload) < off + hsz:
        return None
    freq, sfn, chtype, ln = struct.unpack_from(hs, payload, off)
    body = payload[off + hsz: off + hsz + ln]
    return ev, phy, freq, sfn, chtype, body

def dl_sch_facts(msg):
    # strict APER BCCH_DL_SCH -> SIB1 / SI identity facts, else None
    try:
        v = _adec("BCCH_DL_SCH_Message", msg, 2)
        if not v:
            return None
        f = sib1_facts(v)
        if f is not None:
            return f
        _, c1 = _choice(v.get("message"), "c1")
        alt, si = _choice(c1, "systemInformation")
        if alt != "systemInformation" or not isinstance(si, dict):
            return None
        ce_alt, r8 = _choice(si.get("criticalExtensions"), "systemInformation-r8")
        if ce_alt != "systemInformation-r8" or not isinstance(r8, dict):
            return None
        sib_list = r8.get("sib-TypeAndInfo")
        if not isinstance(sib_list, list) or not sib_list:
            return None
        si_types = []
        for item in sib_list:
            k, _ = _choice(item)
            if isinstance(k, str):
                si_types.append(k)
        if si_types:
            return {"si_types": sorted(set(si_types))}
        return None
    except Exception:
        return None

def sib1_facts(top):
    if not isinstance(top, dict):
        return None
    _, c1 = _choice(top.get("message"), "c1")
    alt, s1 = _choice(c1, "systemInformationBlockType1")
    if alt != "systemInformationBlockType1" or not isinstance(s1, dict):
        return None
    cari = s1.get("cellAccessRelatedInfo")
    if not isinstance(cari, dict):
        return None
    out = {}
    cell_id = _norm_bitstr(cari.get("cellIdentity"))
    tac = _norm_bitstr(cari.get("trackingAreaCode"))
    if cell_id is not None:
        out["cell_id"] = cell_id
    if tac is not None:
        out["tac"] = tac
    plmn_list = cari.get("plmn-IdentityList")
    if isinstance(plmn_list, list) and plmn_list:
        first = plmn_list[0]
        if isinstance(first, dict):
            plmn = first.get("plmn-Identity")
            if isinstance(plmn, dict):
                mcc = _norm_plmn_digits(plmn.get("mcc"))
                mnc = _norm_plmn_digits(plmn.get("mnc"))
                if mcc is not None:
                    out["mcc"] = mcc
                if mnc is not None:
                    out["mnc"] = mnc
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
        unmapped = 0
        phy_samples = []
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
                        ev, phy, freq, sfn, chtype, msg = pr
                        ch_name = resolve_channel(ev, chtype)
                        rec = {"pci": phy, "earfcn": freq, "src": "diag",
                               "ch": ch_name if ch_name is not None else "unmapped:%d:0x%x" % (ev, chtype),
                               "t": time.time()}
                        if ch_name is None:
                            unmapped += 1
                        elif msg:
                            if ch_name == "BCCH_BCH":
                                v = _adec("BCCH_BCH_Message", msg, 2)
                                if v:
                                    mfp = mib_facts(v)
                                    if mfp:
                                        mibs.append((qc_ts(struct.unpack("<Q", h[4:12])[0]), mfp))
                            elif ch_name == "PCCH":
                                v = _adec("PCCH_Message", msg, 2)
                                if v:
                                    pages += 1
                                    page_recs += page_count(v)
                            elif ch_name == "BCCH_DL_SCH":
                                f2 = dl_sch_facts(msg)
                                if f2:
                                    rec.update(f2)
                                    if f2.get("cell_id") is not None:
                                        try:
                                            c2 = sqlite3.connect(RFDB, timeout=10)
                                            c2.execute("CREATE TABLE IF NOT EXISTS sib1(ts REAL,pci INTEGER,earfcn INTEGER,data TEXT)")
                                            c2.execute("INSERT INTO sib1 VALUES(?,?,?,?)",
                                                       (time.time(), phy, freq, json.dumps(f2)))
                                            c2.commit(); c2.close()
                                        except Exception:
                                            pass
                        prev = cells.get((phy, freq))
                        if prev:
                            prev.update(rec)
                            cells[(phy, freq)] = prev
                        else:
                            cells[(phy, freq)] = rec
                        n_parsed += 1
            st["offsets"][path] = off
            f.close()
            if off >= sz and st.setdefault("sha", {}).get(path) != sz:
                try:
                    import hashlib
                    hsh = hashlib.sha256(open(p, "rb").read()).hexdigest()[:32]
                    c2 = sqlite3.connect(RFDB, timeout=10)
                    c2.execute("CREATE TABLE IF NOT EXISTS ring_manifest"
                               "(path TEXT PRIMARY KEY,size INTEGER,sha TEXT,ts REAL)")
                    c2.execute("INSERT OR REPLACE INTO ring_manifest VALUES(?,?,?,?)",
                               (path, sz, hsh, time.time()))
                    c2.commit(); c2.close()
                    st["sha"][path] = sz
                except Exception:
                    pass
        if n_parsed > 0:
            for k, r in cells.items():
                if k in known:
                    known[k].update(r)
                else:
                    known[k] = r
        cells = known
        if phy_samples:
            try:
                st["qc_offset"] = round(
                    phy_samples[-1][0] - os.path.getmtime(
                        os.path.join(RING, sorted(os.listdir(RING))[-1])), 1)
            except Exception:
                pass
            try:
                c = sqlite3.connect(RFDB, timeout=10)
                c.execute("CREATE TABLE IF NOT EXISTS phy(ts REAL,rssi INTEGER)")
                step = max(1, len(phy_samples) // 240)
                c.executemany("INSERT INTO phy VALUES(?,?)",
                              phy_samples[::step][-240:])
                c.commit(); c.close()
                tail = phy_samples[::step][-180:]
                tmp = PHY_F + ".tmp"
                json.dump({"ts": time.time(), "vals": [v for _, v in tail],
                           "last_rssi": phy_samples[-1][1],
                           "n": len(phy_samples)}, open(tmp, "w"))
                os.replace(tmp, PHY_F)
            except Exception:
                pass
        if mibs or pages:
            try:
                c = sqlite3.connect(RFDB, timeout=10)
                c.execute("CREATE TABLE IF NOT EXISTS mib(ts REAL,json TEXT)")
                c.execute("CREATE TABLE IF NOT EXISTS paging(ts REAL,n INTEGER,recs INTEGER)")
                for t, f in mibs[-40:]:
                    c.execute("INSERT INTO mib VALUES(?,?)", (t, json.dumps(f)))
                if pages:
                    c.execute("INSERT INTO paging VALUES(?,?,?)",
                              (time.time(), pages, page_recs))
                c.commit(); c.close()
            except Exception:
                pass
        if mibs:
            fp = mibs[-1][1]
            tmp = MIB_F + ".tmp"
            json.dump({"ts": time.time(), "last": fp,
                       "fps": [f for _, f in mibs][-20:]}, open(tmp, "w"))
            os.replace(tmp, MIB_F)
            for r in known.values():
                r["mib"] = fp
                r["mib_t"] = mibs[-1][0]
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
        unmapped = 0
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
                      "mibs": len(mibs), "pages": pages, "unmapped": unmapped}))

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
