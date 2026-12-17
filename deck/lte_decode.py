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
RING_DIRS = ("/root/deck/lte/usb_ring", "/root/deck/lte/ring")
RF_STATE_F = "/data/local/tmp/rf_state.json"

try:
    from diag_parsers import DIAG_PARSERS, dispatch_diag_log
except ImportError:
    from deck.diag_parsers import DIAG_PARSERS, dispatch_diag_log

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

def _choice_get(obj, key):
    if isinstance(obj, dict):
        return obj.get(key)
    if isinstance(obj, (tuple, list)) and len(obj) == 2 and obj[0] == key:
        return obj[1]
    return None


def _norm_bitstr(val):
    if isinstance(val, tuple) and len(val) == 2 and isinstance(val[0], int) and isinstance(val[1], int):
        return val[0]
    return val


def _norm_plmn_digits(val):
    if val is None:
        return None
    if isinstance(val, (list, tuple)):
        if not val:
            return None
        if all(isinstance(d, int) for d in val):
            return "".join(str(d) for d in val)
    return val


def _extract_sib1_dict(s1):
    if not isinstance(s1, dict):
        return None
    if "cellAccessRelatedInfo" not in s1 and "criticalExtensions" in s1:
        ce = s1.get("criticalExtensions")
        if isinstance(ce, dict):
            s1 = ce.get("systemInformationBlockType1", ce)
        elif isinstance(ce, (tuple, list)) and len(ce) == 2:
            s1 = ce[1]
    if not isinstance(s1, dict):
        return None
    cari = s1.get("cellAccessRelatedInfo")
    if not isinstance(cari, dict):
        return None
    cell_id = _norm_bitstr(cari.get("cellIdentity"))
    tac = _norm_bitstr(cari.get("trackingAreaCode"))
    mcc = None
    mnc = None
    plmn_list = cari.get("plmn-IdentityList")
    if isinstance(plmn_list, (list, tuple)) and plmn_list:
        first = plmn_list[0]
        if isinstance(first, dict):
            pi = first.get("plmn-Identity")
            if isinstance(pi, dict):
                mcc = _norm_plmn_digits(pi.get("mcc"))
                mnc = _norm_plmn_digits(pi.get("mnc"))
    out = {"cell_id": cell_id, "tac": tac, "mcc": mcc, "mnc": mnc}
    if not any(v is not None for v in out.values()):
        return None
    return out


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
                c1 = _choice_get(m, "c1")
                si = _choice_get(c1, "systemInformation")
                ce = si.get("criticalExtensions") if isinstance(si, dict) else None
                r8 = _choice_get(ce, "systemInformation-r8")
                if r8 is None:
                    r8 = _choice_get(_choice_get(ce, "c1"), "systemInformation-r8")
                lst = (r8 or {}).get("si-MessageList", []) if isinstance(r8, dict) else []
                if lst:
                    first = lst[0]
                    if isinstance(first, dict):
                        f = {"si_types": sorted(k for k in first if k.startswith("sIB"))}
                    elif isinstance(first, (tuple, list)) and len(first) == 2 and isinstance(first[0], str):
                        f = {"si_types": [first[0]]}
            except Exception:
                pass
        return f
    except Exception:
        return None


def sib1_facts(top):
    if not isinstance(top, dict):
        return None
    msg = top.get("message")
    c1 = _choice_get(msg, "c1")
    if c1 is None:
        return None
    s1 = _choice_get(c1, "systemInformationBlockType1")
    if s1 is not None:
        res = _extract_sib1_dict(s1)
        if res is not None:
            return res
    si = _choice_get(c1, "systemInformation")
    if isinstance(si, dict):
        ce = si.get("criticalExtensions")
        r8 = _choice_get(ce, "systemInformation-r8")
        if r8 is None:
            r8 = _choice_get(_choice_get(ce, "c1"), "systemInformation-r8")
        if isinstance(r8, dict):
            for item in r8.get("si-MessageList") or []:
                s1_item = _choice_get(item, "sIB1")
                if s1_item is not None:
                    res = _extract_sib1_dict(s1_item)
                    if res is not None:
                        return res
    return None


def read_sim_state(existing_state=None):
    try:
        with open(RF_STATE_F) as fh:
            d = json.load(fh)
        if isinstance(d, dict):
            sim = d.get("sim")
            if isinstance(sim, str) and sim:
                return sim
    except Exception:
        pass
    if isinstance(existing_state, dict):
        sim = existing_state.get("sim")
        if isinstance(sim, str) and sim:
            return sim
    return "UNKNOWN"


def load_state():
    try:
        with open(STATE_F) as fh:
            st = json.load(fh)
        if isinstance(st, dict):
            st.setdefault("offsets", {})
            return st
    except Exception:
        pass
    return {"offsets": {}}


def save_state(st):
    tmp = STATE_F + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(st, fh)
    os.replace(tmp, STATE_F)


def db_upsert_obs(ts, sim, data):
    c = sqlite3.connect(RFDB, timeout=10)
    try:
        c.execute("CREATE TABLE IF NOT EXISTS cells(ts REAL,sim TEXT,data TEXT)")
        c.execute("INSERT INTO cells VALUES(?,?,?)", (ts, sim, json.dumps(data)))
        c.commit()
    finally:
        c.close()


def db_insert_signalling(events):
    if not events:
        return
    c = sqlite3.connect(RFDB, timeout=10)
    try:
        c.execute(
            "CREATE TABLE IF NOT EXISTS signalling("
            "ts REAL,log_type INTEGER,rat TEXT,direction TEXT,"
            "channel TEXT,msg_type TEXT,payload_len INTEGER,meta TEXT)"
        )
        c.executemany(
            "INSERT INTO signalling VALUES(?,?,?,?,?,?,?,?)",
            [
                (
                    ev["ts"],
                    ev["log_type"],
                    ev["rat"],
                    ev["direction"],
                    ev["channel"],
                    ev["msg_type"],
                    ev["payload_len"],
                    json.dumps(ev.get("meta") or {}),
                )
                for ev in events
            ],
        )
        c.commit()
    finally:
        c.close()


def decode_once():
    sig_events = []
    try:
        st = load_state()
        known = {}
        try:
            with open(CELLS_F) as fh:
                for r in json.load(fh):
                    known[(r.get("pci"), r.get("earfcn"))] = r
        except Exception:
            pass
        cells = {}
        n_parsed = 0
        phy_samples = []
        mibs = []
        pages = 0
        page_recs = 0
        latest_dlf_mtime = 0.0
        for ring_dir in RING_DIRS:
            try:
                names = sorted(os.listdir(ring_dir))
            except OSError:
                continue
            for name in names:
                if not name.endswith(".dlf"):
                    continue
                p = os.path.join(ring_dir, name)
                try:
                    fst = os.stat(p)
                except OSError:
                    continue
                sz = fst.st_size
                if fst.st_mtime > latest_dlf_mtime:
                    latest_dlf_mtime = fst.st_mtime
                off = st["offsets"].get(p, 0)
                if off > sz:
                    off = 0
                if off >= sz:
                    continue
                with open(p, "rb") as f:
                    f.seek(off)
                    while True:
                        h = f.read(12)
                        if len(h) < 12:
                            break
                        ln, lt = struct.unpack("<HH", h[:4])
                        if ln < 12 or off + ln > sz:
                            break
                        body = f.read(ln - 12)
                        if len(body) < ln - 12:
                            break
                        off += ln
                        if lt == LOG_PHY_SERING and len(body) >= PHY_RSSI_OFF + 1:
                            q = struct.unpack("<Q", h[4:12])[0]
                            rssi = body[PHY_RSSI_OFF] - 256 if body[PHY_RSSI_OFF] >= 128 else body[PHY_RSSI_OFF]
                            if -140 <= rssi <= -20:
                                phy_samples.append((qc_ts(q), rssi))
                                if len(phy_samples) > 6000:
                                    del phy_samples[:4000]
                        elif lt == LOG_PCCH_V9:
                            v = _adec("PCCH_Message", body, 2)
                            if v:
                                pages += 1
                                page_recs += page_count(v)
                        elif lt == LOG_RRC_OTA and len(body) == ln - 12:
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
                                                    try:
                                                        c2 = sqlite3.connect(RFDB, timeout=10)
                                                        c2.execute("CREATE TABLE IF NOT EXISTS sib1(ts REAL,pci INTEGER,earfcn INTEGER,data TEXT)")
                                                        c2.execute("INSERT INTO sib1 VALUES(?,?,?,?)",
                                                                   (time.time(), phy, freq, json.dumps(f2)))
                                                        c2.commit(); c2.close()
                                                    except Exception:
                                                        pass
                                cells[(phy, freq)] = rec
                                n_parsed += 1
                        elif lt in DIAG_PARSERS:
                            q = struct.unpack("<Q", h[4:12])[0]
                            ev = dispatch_diag_log(lt, body, qc_ts(q))
                            if ev is not None:
                                sig_events.append(ev)
                st["offsets"][p] = off
                if off >= sz and st.setdefault("sha", {}).get(p) != sz:
                    try:
                        import hashlib
                        with open(p, "rb") as hf:
                            hsh = hashlib.sha256(hf.read()).hexdigest()[:32]
                        c2 = sqlite3.connect(RFDB, timeout=10)
                        c2.execute("CREATE TABLE IF NOT EXISTS ring_manifest"
                                   "(path TEXT PRIMARY KEY,size INTEGER,sha TEXT,ts REAL)")
                        c2.execute("INSERT OR REPLACE INTO ring_manifest VALUES(?,?,?,?)",
                                   (p, sz, hsh, time.time()))
                        c2.commit(); c2.close()
                        st["sha"][p] = sz
                    except Exception:
                        pass
        if n_parsed > 0:
            known.update(cells)
        cells = known
        if sig_events:
            try:
                db_insert_signalling(sig_events)
            except Exception:
                pass
        if phy_samples:
            if latest_dlf_mtime > 0:
                try:
                    st["qc_offset"] = round(phy_samples[-1][0] - latest_dlf_mtime, 1)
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
                with open(tmp, "w") as fh:
                    json.dump({"ts": time.time(), "vals": [v for _, v in tail],
                               "last_rssi": phy_samples[-1][1],
                               "n": len(phy_samples)}, fh)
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
            with open(tmp, "w") as fh:
                json.dump({"ts": time.time(), "last": fp,
                           "fps": [f for _, f in mibs][-20:]}, fh)
            os.replace(tmp, MIB_F)
            for r in known.values():
                r["mib"] = fp
                r["mib_t"] = mibs[-1][0]
        if pages:
            tmp = PAGE_F + ".tmp"
            with open(tmp, "w") as fh:
                json.dump({"ts": time.time(), "pages": pages, "recs": page_recs}, fh)
            os.replace(tmp, PAGE_F)
            for r in known.values():
                r["paging_win"] = pages
                r["paging_recs"] = page_recs
        try:
            tmp = CELLS_F + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(list(known.values())[-200:], fh)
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
    # merge into lte_state.json written by lte_watch; do not clobber its fields
    ls = {}
    try:
        with open(LTE_STATE) as fh:
            ls = json.load(fh)
    except Exception:
        pass
    sim = read_sim_state(ls)
    rat_counts = {}
    if isinstance(ls.get("rat_counts"), dict):
        for k, v in ls["rat_counts"].items():
            if isinstance(v, int):
                rat_counts[k] = v
    for ev in sig_events:
        rat = ev["rat"]
        rat_counts[rat] = rat_counts.get(rat, 0) + 1
    recent_sig = list(ls.get("recent_signalling") or [])
    for ev in sig_events[-20:]:
        recent_sig.append({
            "ts": ev["ts"],
            "rat": ev["rat"],
            "direction": ev["direction"],
            "channel": ev["channel"],
            "msg_type": ev["msg_type"],
            "payload_len": ev["payload_len"],
        })
    recent_sig = recent_sig[-20:]
    if cells:
        latest = sorted(cells.values(), key=lambda r: r["t"], reverse=True)[:40]
        db_upsert_obs(time.time(), sim, latest)
        upd = {"state": "DIAG_SIB_LIVE", "sim": sim, "cells": latest,
               "ts": time.strftime("%FT%T%z"), "rrc_logs_total": n_parsed,
               "mib_obs": len(mibs), "paging_win": pages,
               "diag_decode_ts": time.time()}
    else:
        upd = {"state": "DIAG_SILENT", "sim": sim, "cells": [],
               "ts": time.strftime("%FT%T%z"), "rrc_logs_total": n_parsed,
               "diag_decode_ts": time.time()}
        if ls.get("cells") and sig_events:
            upd.pop("cells", None)
            upd.pop("state", None)
    if rat_counts or sig_events:
        upd["rat_counts"] = rat_counts
        upd["signalling_total"] = sum(rat_counts.values())
        upd["recent_signalling"] = recent_sig
    if ls.get("diag_decode_ts", 0) and n_parsed == 0 and not mibs and not pages and not sig_events:
        pass  # nothing new decoded; keep prior decoded fields
    else:
        ls.update(upd)
    tmp = LTE_STATE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(ls, fh)
    os.replace(tmp, LTE_STATE)
    print(json.dumps({"rrc_parsed": n_parsed, "cells": len(cells),
                      "mibs": len(mibs), "pages": pages,
                      "signalling": len(sig_events)}))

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
