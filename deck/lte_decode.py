#!/usr/bin/env python3
# lte_decode.py — DLF -> SIB1 cell facts -> rf.db cells + lte_state.json
# Parses native DLF (12B log headers), handles LOG_LTE_RRC_OTA_MSG_LOG_C (0xB0C0),
# decodes BCCH-DL-SCH SIBs with pycrate. Live data only; no fabrication.
import collections, errno, fcntl, hashlib, importlib, json, math, ntpath, os, re, stat, struct, subprocess, sys, tempfile, threading, time
import sqlite3

PYLIBS_DIR = "/root/deck/pylibs"
PYCRATE_FALLBACK_BASE_URL = "http://127.0.0.1:8099/"
_HTML_PREFIXES = (
    b"<!doctype html",
    b"<html",
    b"<head",
    b"<body",
    b"<script",
    b"<title",
    b"<?xml",
)

for p in (os.path.dirname(os.path.abspath(__file__)), PYLIBS_DIR):
    if p and p not in sys.path:
        sys.path.insert(0, p)

from state_io import atomic_update_json, atomic_write_json
try:
    import trusted_io
    from rfdb_fleet import (
        DEFAULT_NODE_ID,
        USB_DIAG_NODE_ID,
        get_local_node_id,
        migrate_rfdb_node_provenance,
        table_has_column,
    )
except ImportError:  # pragma: no cover - package import path
    from deck import trusted_io
    from deck.rfdb_fleet import (
        DEFAULT_NODE_ID,
        USB_DIAG_NODE_ID,
        get_local_node_id,
        migrate_rfdb_node_provenance,
        table_has_column,
    )

RINGS = ["/root/deck/lte/usb_ring", "/root/deck/lte/ring"]
RING = RINGS[-1]


def _ring_node_id(ring):
    if os.path.basename(os.path.normpath(ring)) == "usb_ring":
        return USB_DIAG_NODE_ID
    return get_local_node_id()


def _manifest_name(ring, path):
    if os.path.basename(os.path.normpath(ring)) == "usb_ring":
        return "usb__" + path
    return path

def _has_pycrate_rrclte():
    try:
        from pycrate_asn1dir import RRCLTE  # noqa: F401
        return RRCLTE is not None
    except Exception:
        return False


def _looks_like_html(data):
    if not data:
        return True
    head = data[:512].lstrip().lower()
    return any(head.startswith(prefix) for prefix in _HTML_PREFIXES)


def _is_safe_zip_member(info, dest_real):
    member = info.filename
    if not member or "\x00" in member:
        return False
    if stat.S_ISLNK(info.external_attr >> 16):
        return False
    if member.startswith(("/", "\\")) or os.path.isabs(member):
        return False
    if ntpath.splitdrive(member)[0]:
        return False
    norm_parts = member.replace("\\", "/").split("/")
    if any(part == ".." for part in norm_parts):
        return False
    target = os.path.realpath(os.path.join(dest_real, *norm_parts))
    return target == dest_real or target.startswith(dest_real + os.sep)


def _download_fallback_payload(name):
    import urllib.request
    resp = urllib.request.urlopen(PYCRATE_FALLBACK_BASE_URL + name, timeout=20)
    try:
        status = getattr(resp, "status", None)
        if isinstance(status, int) and status != 200:
            return None
        headers = getattr(resp, "headers", None)
        if headers is not None and hasattr(headers, "get"):
            ctype = headers.get("Content-Type") or ""
            if "text/html" in ctype.lower():
                return None
        data = resp.read()
    finally:
        close = getattr(resp, "close", None)
        if callable(close):
            close()
    if not isinstance(data, (bytes, bytearray)) or not data:
        return None
    data = bytes(data)
    if _looks_like_html(data):
        return None
    return data


def _write_temp_file(directory, prefix, suffix, data):
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=prefix, suffix=suffix)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return tmp_path


def _unlink_quiet(path):
    if path:
        try:
            os.unlink(path)
        except OSError:
            pass


def ensure_pycrate():
    if _has_pycrate_rrclte():
        return True
    import zipfile
    pylibs_dir = PYLIBS_DIR
    lock_fh = None
    try:
        os.makedirs(pylibs_dir, exist_ok=True)
        lock_path = os.path.join(pylibs_dir, ".pycrate.lock")
        lock_fh = open(lock_path, "a+")
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)

        if pylibs_dir not in sys.path:
            sys.path.insert(0, pylibs_dir)
        importlib.invalidate_caches()
        if _has_pycrate_rrclte():
            return True

        dest_real = os.path.realpath(pylibs_dir)
        for name in ("sys.py", "pycrate-0.8.1-py2.py3-none-any.whl", "pycrate.whl"):
            try:
                data = _download_fallback_payload(name)
            except Exception:
                continue
            if not data:
                continue

            if name == "sys.py":
                try:
                    compile(data, "sys.py", "exec")
                except Exception:
                    continue
                tmp_path = None
                try:
                    tmp_path = _write_temp_file(pylibs_dir, ".sys.py.", ".tmp", data)
                    os.replace(tmp_path, os.path.join(pylibs_dir, "sys.py"))
                    tmp_path = None
                except Exception:
                    _unlink_quiet(tmp_path)
                continue

            tmp_path = None
            try:
                tmp_path = _write_temp_file(pylibs_dir, ".pycrate.", ".whl.tmp", data)
                if not zipfile.is_zipfile(tmp_path):
                    continue
                with zipfile.ZipFile(tmp_path, "r") as zf:
                    infos = zf.infolist()
                    if not infos:
                        continue
                    if not all(_is_safe_zip_member(info, dest_real) for info in infos):
                        continue
                    if zf.testzip() is not None:
                        continue
                    zf.extractall(pylibs_dir)
                os.replace(tmp_path, os.path.join(pylibs_dir, "pycrate.whl"))
                tmp_path = None
            except Exception:
                continue
            finally:
                _unlink_quiet(tmp_path)

            if pylibs_dir not in sys.path:
                sys.path.insert(0, pylibs_dir)
            importlib.invalidate_caches()
            if _has_pycrate_rrclte():
                return True
    except Exception:
        return False
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                lock_fh.close()
            except Exception:
                pass
    return False

LOG_RRC_OTA = 0xB0C0
LOG_PHY_SERING = 0xB112          # 212-byte serving/PHY measurement log
PHY_RSSI_OFF = 17                # i8 antenna-level RX level, dBm (field-verified range -127..-75)
PHY_F = "/data/adb/edge-core/phy_rssi.json"
QC_EPOCH = 315964800             # 1980-01-06 00:00:00 UTC (GPS epoch)
GPS_UTC_LEAP_SECONDS = 18        # GPS - UTC leap seconds since 2017-01-01 (offline default)
ENV_GPS_UTC_LEAP_SECONDS = "DECK_GPS_UTC_LEAP_SECONDS"


def get_gps_utc_leap_seconds():
    raw = os.environ.get(ENV_GPS_UTC_LEAP_SECONDS)
    if raw is not None and raw.strip() != "":
        try:
            val = float(raw)
            if math.isfinite(val):
                return int(val) if val.is_integer() else val
        except ValueError:
            pass
    return GPS_UTC_LEAP_SECONDS


def qc_ts(q, leap_seconds=None):
    leap = get_gps_utc_leap_seconds() if leap_seconds is None else leap_seconds
    return (q >> 20) / 50.0 + QC_EPOCH - leap + (q & 0xFFFFF) / (0x100000 * 50.0)

CH_BCCH_BCH, CH_BCCH_DLSCH, CH_PCCH, CH_CCCH, CH_DL_DCCH = 0x2d, 0x2e, 0x2f, 0x30, 0x31
CH_NAMES = {CH_BCCH_BCH: "BCCH_BCH_NB", CH_BCCH_DLSCH: "BCCH_DL_SCH_NB",
            CH_PCCH: "PCCH_NB", CH_CCCH: "DL_CCCH_NB", CH_DL_DCCH: "DL_DCCH_NB"}

# Qualcomm 0xB0C0 LTE RRC OTA channel tables matching qcsuper
# (deck/lte/qcsuper/src/qcsuper/protocol/log_types.py & modules/pcap_dump.py)
_LTE_CH_NB = {
    45: "BCCH_BCH_NB",
    46: "BCCH_DL_SCH_NB",
    47: "PCCH_NB",
    48: "DL_CCCH_NB",
    49: "DL_DCCH_NB",
    50: "UL_CCCH_NB",
    52: "UL_DCCH_NB",
}
_LTE_CH_V9 = {
    8: "BCCH_BCH",
    9: "BCCH_DL_SCH",
    10: "MCCH",
    11: "PCCH",
    12: "DL_CCCH",
    13: "DL_DCCH",
    14: "UL_CCCH",
    15: "UL_DCCH",
}
_LTE_CH_V0 = {
    1: "BCCH_BCH",
    2: "BCCH_DL_SCH",
    3: "MCCH",
    4: "PCCH",
    5: "DL_CCCH",
    6: "DL_DCCH",
    7: "UL_CCCH",
    8: "UL_DCCH",
}
_LTE_CH_V14 = {
    1: "BCCH_BCH",
    2: "BCCH_DL_SCH",
    4: "MCCH",
    5: "PCCH",
    6: "DL_CCCH",
    7: "DL_DCCH",
    8: "UL_CCCH",
    9: "UL_DCCH",
}
_LTE_CH_V19 = {
    1: "BCCH_BCH",
    3: "BCCH_DL_SCH",
    6: "MCCH",
    7: "PCCH",
    8: "DL_CCCH",
    9: "DL_DCCH",
    10: "UL_CCCH",
    11: "UL_DCCH",
}

_LTE_CH_TABLE_V9 = {**_LTE_CH_NB, **_LTE_CH_V9}
_LTE_CH_TABLE_V14 = {**_LTE_CH_NB, **_LTE_CH_V14}
_LTE_CH_TABLE_V19 = {**_LTE_CH_NB, **_LTE_CH_V19}
_LTE_CH_TABLE_V0 = {**_LTE_CH_NB, **_LTE_CH_V0}


def resolve_lte_channel(ext_header_ver, chtype):
    """Map Qualcomm 0xB0C0 (ext_header_ver, chtype) to canonical logical channel name."""
    if chtype in (254, 255):
        return None
    if 52 < chtype <= 61:
        chtype -= 9
    if ext_header_ver in (14, 15, 16, 20, 24, 25):
        table = _LTE_CH_TABLE_V14
    elif ext_header_ver == 19 or ext_header_ver >= 26:
        table = _LTE_CH_TABLE_V19
    elif ext_header_ver in (9, 12):
        table = _LTE_CH_TABLE_V9
    else:
        table = _LTE_CH_TABLE_V0
    return table.get(chtype)
RFDB = "/root/deck/rf.db"
LTE_STATE = "/data/adb/edge-core/lte_state.json"
RF_STATE = trusted_io.DEFAULT_RF_STATE_PATH
STATE_F = "/data/adb/edge-core/decode_state.json"
LOCK_F = None
CELLS_F = "/data/adb/edge-core/decoded_cells.json"
MIB_F = "/data/adb/edge-core/mib_obs.json"
PAGE_F = "/data/adb/edge-core/paging_obs.json"
LOG_PCCH_V9 = 0xB0CB

EXIT_OK = 0
EXIT_ERR = 1
EXIT_BUSY = 2


def _decode_lock_path():
    if LOCK_F is not None:
        return LOCK_F
    return os.path.abspath(STATE_F) + ".lock"


def _exit_code_for_result(res):
    if isinstance(res, dict):
        if res.get("busy"):
            return EXIT_BUSY
        if not res.get("ok", True):
            return EXIT_ERR
    return EXIT_OK

import copy
_rspec = None
_nbiot_rspec = None
_rrc_cache = {}
def _rrc_spec(nbiot=False):
    global _rspec, _nbiot_rspec
    if nbiot:
        if _nbiot_rspec is None:
            try:
                from pycrate_asn1dir import RRCLTE as _R
                _nbiot_rspec = _R.NBIOT_RRC_Definitions()
            except Exception:
                _nbiot_rspec = False
        return _nbiot_rspec
    if _rspec is None:
        try:
            from pycrate_asn1dir import RRCLTE as _R
            _rspec = _R.EUTRA_RRC_Definitions()
        except Exception:
            _rspec = False
    return _rspec

def _adec(cls_name, b, maxoff=1, nbiot=None):
    if nbiot is None:
        nbiot = cls_name.endswith("_NB")
    sp = _rrc_spec(nbiot=nbiot)
    if not sp:
        return None
    cache_key = ("nb", cls_name) if nbiot else cls_name
    v = _rrc_cache.get(cache_key)
    if v is None:
        cls = getattr(sp, cls_name, None)
        if cls is None:
            return None
        v = copy.deepcopy(cls)
        _rrc_cache[cache_key] = v
    for o in range(0, maxoff):
        bb = b[o:]
        if not bb:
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

def mib_nb_facts(val):
    if not isinstance(val, dict):
        return None
    m = val.get("message")
    if not isinstance(m, dict):
        return None
    op = m.get("operationModeInfo-r13")
    if isinstance(op, tuple) and op:
        op_mode = op[0]
    elif isinstance(op, str):
        op_mode = op
    elif isinstance(op, dict) and op:
        op_mode = next(iter(op))
    else:
        op_mode = None
    pe = m.get("partEARFCN-r17")
    pe_s = pe[1] if isinstance(pe, tuple) and len(pe) >= 2 else pe
    pe_s = _bitstr_val(pe_s)
    return {
        "rat": "NB-IoT",
        "sched_sib1": m.get("schedulingInfoSIB1-r13"),
        "si_value_tag": m.get("systemInfoValueTag-r13"),
        "op_mode": op_mode,
        "ab_enabled": m.get("ab-Enabled-r13"),
        "part_earfcn": None if pe_s is None else str(pe_s),
    }

def page_count(val):
    if not isinstance(val, dict):
        return 0
    c1 = _choice_get(val.get("message"), "c1")
    p = _choice_get(c1, "paging")
    if not isinstance(p, dict):
        return 0
    recs = p.get("pagingRecordList")
    return len(recs) if isinstance(recs, list) else 0

def page_nb_count(val):
    if not isinstance(val, dict):
        return 0
    c1 = _choice_get(val.get("message"), "c1")
    p = _choice_get(c1, "paging-r13")
    if not isinstance(p, dict):
        return 0
    recs = p.get("pagingRecordList-r13")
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
    base_hs = "<" + fmt + "HBH"
    base_hsz = struct.calcsize(base_hs)
    if len(payload) < off + base_hsz:
        return None
    sib_hs = "<" + fmt + "HB4xH"
    sib_hsz = struct.calcsize(sib_hs)
    base_len = struct.unpack_from("<H", payload, off + base_hsz - 2)[0]
    avail_base = len(payload) - (off + base_hsz)
    hs = base_hs
    hsz = base_hsz
    if base_len != avail_base and len(payload) >= off + sib_hsz:
        sib_len = struct.unpack_from("<H", payload, off + sib_hsz - 2)[0]
        avail_sib = len(payload) - (off + sib_hsz)
        if sib_len == avail_sib or (
            (base_len == 0 or base_len > avail_base)
            and sib_len <= avail_sib
        ):
            hs = sib_hs
            hsz = sib_hsz
    freq, sfn, chtype, ln = struct.unpack_from(hs, payload, off)
    if chtype in (254, 255):
        return None
    if len(payload) - (off + hsz) < ln:
        return None
    body = payload[off + hsz: off + hsz + ln]
    return phy, freq, sfn, chtype, body, ev


def dispatch_rrc_ota(body, qc_ts_raw, now=None, adec_fn=None, dl_sch_fn=None, dl_sch_nb_fn=None):
    """Parse and strictly dispatch a 0xB0C0 LTE/NB-IoT RRC OTA frame by resolved logical channel."""
    pr = parse_ext(body)
    if not pr:
        return None
    phy, freq, sfn, chtype, msg, ev = pr
    ch_name = resolve_lte_channel(ev, chtype)
    if ch_name is None:
        return None
    if now is None:
        now = time.time()
    use_adec = _adec if adec_fn is None else adec_fn
    is_nb = ch_name.endswith("_NB")
    rat = "NB-IoT" if is_nb else "E-UTRA"
    rec = {"pci": phy, "earfcn": freq, "src": "diag", "ch": ch_name, "t": now}
    if is_nb:
        rec["rat"] = "NB-IoT"
    mib_obs = None
    pages = 0
    page_recs = 0
    sib1_row = None
    if msg:
        if ch_name == "BCCH_BCH":
            v = use_adec("BCCH_BCH_Message", msg, 1)
            if v:
                mfp = mib_facts(v)
                if mfp:
                    mib_obs = (qc_ts(qc_ts_raw), mfp)
        elif ch_name == "PCCH":
            v = use_adec("PCCH_Message", msg, 1)
            if v:
                pages = 1
                page_recs = page_count(v)
        elif ch_name == "BCCH_DL_SCH":
            if dl_sch_fn is not None:
                f2 = dl_sch_fn(msg)
            elif dl_sch_facts is _default_dl_sch_facts and use_adec is not _adec:
                f2 = dl_sch_facts(msg, adec_fn=use_adec)
            else:
                f2 = dl_sch_facts(msg)
            if f2:
                rec.update(f2)
                if f2.get("cell_id") is not None:
                    sib1_row = (now, phy, freq, json.dumps(f2))
        elif ch_name == "BCCH_BCH_NB":
            v = use_adec("BCCH_BCH_Message_NB", msg, 1)
            if v:
                mfp = mib_nb_facts(v)
                if mfp:
                    mib_obs = (qc_ts(qc_ts_raw), mfp)
        elif ch_name == "PCCH_NB":
            v = use_adec("PCCH_Message_NB", msg, 1)
            if v:
                pages = 1
                page_recs = page_nb_count(v)
        elif ch_name == "BCCH_DL_SCH_NB":
            if dl_sch_nb_fn is not None:
                f2 = dl_sch_nb_fn(msg)
            elif dl_sch_nb_facts is _default_dl_sch_nb_facts and use_adec is not _adec:
                f2 = dl_sch_nb_facts(msg, adec_fn=use_adec)
            else:
                f2 = dl_sch_nb_facts(msg)
            if f2:
                rec.update(f2)
                if f2.get("cell_id") is not None:
                    sib1_row = (now, phy, freq, json.dumps(f2))
    return {
        "phy": phy,
        "freq": freq,
        "sfn": sfn,
        "ev": ev,
        "chtype": chtype,
        "ch": ch_name,
        "rat": rat,
        "rec": rec,
        "mib": mib_obs,
        "pages": pages,
        "page_recs": page_recs,
        "sib1_row": sib1_row,
    }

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

def dl_sch_facts(msg, adec_fn=None):
    # strict offset-0 UPER BCCH_DL_SCH -> SIB1 / SI identity facts, else None
    try:
        v = (_adec if adec_fn is None else adec_fn)("BCCH_DL_SCH_Message", msg, 1)
        if not v:
            return None
        return _dl_sch_facts_from_val(v)
    except Exception:
        return None


_default_dl_sch_facts = dl_sch_facts


def _extract_sib1_nb_fields(s1):
    if not isinstance(s1, dict):
        return None
    cari = s1.get("cellAccessRelatedInfo-r13")
    if not isinstance(cari, dict):
        cari = {}
    cell_id = _bitstr_val(cari.get("cellIdentity-r13"))
    tac = _bitstr_val(cari.get("trackingAreaCode-r13"))
    plmn_list = cari.get("plmn-IdentityList-r13")
    pl = {}
    if isinstance(plmn_list, list) and plmn_list:
        first = plmn_list[0]
        if isinstance(first, dict):
            inner = first.get("plmn-Identity-r13")
            if not isinstance(inner, dict):
                inner = first.get("plmn-Identity")
            pl = inner if isinstance(inner, dict) else first
    out = {
        "cell_id": cell_id,
        "tac": tac,
        "mcc": pl.get("mcc"),
        "mnc": pl.get("mnc"),
    }
    if any(v is not None for v in out.values()):
        out["rat"] = "NB-IoT"
        return out
    return None


def _si_nb_items_from_c1(c1):
    si = _choice_get(c1, "systemInformation-r13")
    if not isinstance(si, dict):
        return []
    ce = si.get("criticalExtensions")
    r13 = _choice_get(ce, "systemInformation-r13")
    if r13 is None:
        r13 = _choice_get(_choice_get(ce, "c1"), "systemInformation-r13")
    if not isinstance(r13, dict):
        return []
    items = r13.get("sib-TypeAndInfo-r13")
    return items if isinstance(items, list) else []


def sib1_nb_facts(top):
    if not isinstance(top, dict):
        return None
    try:
        c1 = _choice_get(top.get("message"), "c1")
        s1 = _choice_get(c1, "systemInformationBlockType1-r13")
        out = _extract_sib1_nb_fields(s1)
        if out:
            return out
    except Exception:
        pass
    return None


def _dl_sch_nb_facts_from_val(v):
    if not isinstance(v, dict):
        return None
    f = sib1_nb_facts(v)
    if f is not None:
        return f
    try:
        c1 = _choice_get(v.get("message"), "c1")
        items = _si_nb_items_from_c1(c1)
        si_types = []
        for item in items:
            if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], str):
                if item[0].lower().startswith("sib"):
                    si_types.append(item[0])
            elif isinstance(item, dict):
                si_types.extend(k for k in item if isinstance(k, str) and k.lower().startswith("sib"))
        if si_types:
            return {"rat": "NB-IoT", "si_types": sorted(set(si_types))}
    except Exception:
        pass
    return None


def dl_sch_nb_facts(msg, adec_fn=None):
    # strict offset-0 UPER BCCH_DL_SCH_NB -> SIB1-NB / SI-NB identity facts, else None
    try:
        v = (_adec if adec_fn is None else adec_fn)("BCCH_DL_SCH_Message_NB", msg, 1)
        if not v:
            return None
        return _dl_sch_nb_facts_from_val(v)
    except Exception:
        return None


_default_dl_sch_nb_facts = dl_sch_nb_facts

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

def _sha256_file(path, chunk_size=65536):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_size), b""):
            h.update(chunk)
    return h.hexdigest()[:32]

_RFDB_SCHEMA = (
    f"CREATE TABLE IF NOT EXISTS sib1(ts REAL,pci INTEGER,earfcn INTEGER,data TEXT,node_id TEXT NOT NULL DEFAULT '{DEFAULT_NODE_ID}')",
    "CREATE INDEX IF NOT EXISTS idx_sib1_pci_ts ON sib1(pci, ts)",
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

def _extract_lte_rssi_hist_rows(cells_rows):
    dedup = {}
    order = []
    for row in cells_rows:
        ts, _sim, data, node_id = row[0], row[1], row[2], row[3]
        try:
            parsed = json.loads(data) if isinstance(data, (str, bytes, bytearray)) else data
        except Exception:
            continue
        if isinstance(parsed, list):
            items = parsed
        elif isinstance(parsed, dict):
            nested = parsed.get("cells")
            items = nested if isinstance(nested, list) else [parsed]
        else:
            continue
        for cell in items:
            if not isinstance(cell, dict):
                continue
            raw_pci = cell.get("pci")
            if isinstance(raw_pci, bool):
                continue
            if isinstance(raw_pci, int):
                pci = raw_pci if 0 <= raw_pci <= 503 else None
            elif isinstance(raw_pci, str) and raw_pci.isascii() and raw_pci.isdigit():
                val = int(raw_pci)
                pci = val if 0 <= val <= 503 else None
            else:
                pci = None
            if pci is None:
                continue
            sig = None
            for field in ("rsrp", "rssi"):
                val = cell.get(field)
                if isinstance(val, bool) or not isinstance(val, (int, float)):
                    continue
                if math.isfinite(val) and -140 <= val <= -20:
                    sig = val
                    break
            if sig is None:
                continue
            dedup_key = ("c:" + str(pci), ts, node_id)
            prev = dedup.get(dedup_key)
            if prev is None:
                dedup[dedup_key] = sig
                order.append(dedup_key)
            elif sig > prev:
                dedup[dedup_key] = sig
    return [(k, ts, dedup[(k, ts, nid)], nid) for (k, ts, nid) in order]

def _flush_rfdb(sib1_rows=(), manifest_rows=(), phy_rows=(),
                mib_rows=(), paging_rows=(), cells_rows=()):
    default_node_id = get_local_node_id()
    padded_cells_rows = _pad_node_rows(cells_rows, 4, default_node_id)
    rssi_hist_rows = _extract_lte_rssi_hist_rows(padded_cells_rows)
    batches = (
        ("INSERT INTO sib1(ts,pci,earfcn,data,node_id) VALUES(?,?,?,?,?)", _pad_node_rows(sib1_rows, 5, default_node_id)),
        ("INSERT OR REPLACE INTO ring_manifest(path,size,sha,ts,node_id) VALUES(?,?,?,?,?)", _pad_node_rows(manifest_rows, 5, default_node_id)),
        ("INSERT INTO phy(ts,rssi,node_id) VALUES(?,?,?)", _pad_node_rows(phy_rows, 3, default_node_id)),
        ("INSERT INTO mib(ts,json,node_id) VALUES(?,?,?)", _pad_node_rows(mib_rows, 3, default_node_id)),
        ("INSERT INTO paging(ts,n,recs,node_id) VALUES(?,?,?,?)", _pad_node_rows(paging_rows, 4, default_node_id)),
        ("INSERT INTO cells(ts,sim,data,node_id) VALUES(?,?,?,?)", padded_cells_rows),
    )
    if not any(rows for _, rows in batches) and not rssi_hist_rows:
        return False
    c = _open_rfdb()
    try:
        c.execute("BEGIN IMMEDIATE")
        for ddl in _RFDB_SCHEMA:
            c.execute(ddl)
        if rssi_hist_rows:
            c.execute(
                f"CREATE TABLE IF NOT EXISTS rssi_hist("
                f"key TEXT,ts REAL,v REAL,node_id TEXT NOT NULL DEFAULT '{default_node_id}')"
            )
        migrate_rfdb_node_provenance(c, default_node_id=default_node_id)
        for sql, rows in batches:
            if rows:
                c.executemany(sql, rows)
        if rssi_hist_rows:
            if table_has_column(c, "rssi_hist", "node_id"):
                c.executemany(
                    "INSERT INTO rssi_hist(key,ts,v,node_id) VALUES(?,?,?,?)",
                    rssi_hist_rows,
                )
            else:
                c.executemany(
                    "INSERT INTO rssi_hist(key,ts,v) VALUES(?,?,?)",
                    [(k, ts, v) for k, ts, v, _ in rssi_hist_rows],
                )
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
    lock_path = _decode_lock_path()
    lock_parent = os.path.dirname(os.path.abspath(lock_path))
    if lock_parent:
        os.makedirs(lock_parent, exist_ok=True)
    lock_fh = open(lock_path, "a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if isinstance(e, BlockingIOError) or e.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                print("decode_busy", file=sys.stderr)
                return {"ok": False, "busy": True, "err": "decode already in progress"}
            raise
        try:
            return _decode_once_locked()
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
    finally:
        lock_fh.close()


def _decode_once_locked():
    latest = []
    db_err = None
    decode_err = None
    cur_sim = trusted_io.read_sim_state(RF_STATE, default="ABSENT")
    try:
        st = load_state()
        known = {}
        try:
            with open(CELLS_F, "r", encoding="utf-8") as fh:
                for r in json.load(fh):
                    known[(r.get("pci"), r.get("earfcn"))] = r
        except Exception:
            pass
        cells = {}
        fresh_cells_by_node = collections.defaultdict(dict)
        n_parsed = 0
        phy_samples_by_node = collections.defaultdict(lambda: collections.deque(maxlen=6000))
        mibs_by_node = collections.defaultdict(list)
        mib_total = 0
        last_mib_cell = None
        last_nb_mib_cell = None
        pages = 0
        page_recs = 0
        eutra_pages = 0
        eutra_page_recs = 0
        nb_pages = 0
        nb_page_recs = 0
        pages_by_node = collections.defaultdict(lambda: [0, 0])
        sib1_rows = []
        manifest_rows = []
        manifest_shas = {}
        pending_offsets = {}
        phy_rows = []
        mib_rows = []
        paging_rows = []
        cells_rows = []
        ring_files = []
        for ring in RINGS:
            try:
                names = sorted(os.listdir(ring))
            except OSError:
                continue
            for path in names:
                ring_files.append((ring, path))
        ring_set = {ring + ":" + path for ring, path in ring_files}
        for k in list(_sha_cache):
            if k not in ring_set:
                del _sha_cache[k]
        for ring, path in ring_files:
            if not path.endswith(".dlf"):
                continue
            ring_node = _ring_node_id(ring)
            p = os.path.join(ring, path)
            st_stat = os.stat(p)
            sz = st_stat.st_size
            ino = st_stat.st_ino
            off = st["offsets"].get(ring + ":" + path, 0)
            if off >= sz:
                continue
            if off == 0:
                hasher = hashlib.sha256()
                hashed_off = 0
            else:
                cached = _sha_cache.get(ring + ":" + path)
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
                            phy_samples_by_node[ring_node].append((qc_ts(q), rssi, ring_node))
                    if lt == LOG_PCCH_V9:
                        v = _adec("PCCH_Message", body, 1)
                        if v:
                            pc = page_count(v)
                            pages += 1
                            page_recs += pc
                            eutra_pages += 1
                            eutra_page_recs += pc
                            pages_by_node[ring_node][0] += 1
                            pages_by_node[ring_node][1] += pc
                    if lt == LOG_RRC_OTA and len(body) == ln - 12:
                        dispatched = dispatch_rrc_ota(body, struct.unpack("<Q", h[4:12])[0])
                        if dispatched:
                            if dispatched["mib"] is not None:
                                mib_ts, mib_fp = dispatched["mib"]
                                mibs_by_node[ring_node].append((mib_ts, mib_fp, ring_node))
                                if mib_fp.get("rat") == "NB-IoT":
                                    last_nb_mib_cell = (dispatched["phy"], dispatched["freq"])
                                else:
                                    last_mib_cell = (dispatched["phy"], dispatched["freq"])
                            if dispatched["pages"]:
                                pages += dispatched["pages"]
                                page_recs += dispatched["page_recs"]
                                if dispatched.get("rat") == "NB-IoT":
                                    nb_pages += dispatched["pages"]
                                    nb_page_recs += dispatched["page_recs"]
                                else:
                                    eutra_pages += dispatched["pages"]
                                    eutra_page_recs += dispatched["page_recs"]
                                pages_by_node[ring_node][0] += dispatched["pages"]
                                pages_by_node[ring_node][1] += dispatched["page_recs"]
                            if dispatched["sib1_row"] is not None:
                                sib1_rows.append(dispatched["sib1_row"] + (ring_node,))
                            cells[(dispatched["phy"], dispatched["freq"])] = dispatched["rec"]
                            fresh_cells_by_node[ring_node][(dispatched["phy"], dispatched["freq"])] = dispatched["rec"]
                            n_parsed += 1
            ring_key = ring + ":" + path
            if hasher is not None:
                _sha_cache[ring_key] = (ino, hashed_off, hasher)
            else:
                _sha_cache.pop(ring_key, None)
            pending_offsets[ring_key] = off
            if off >= sz and st.setdefault("sha", {}).get(ring_key) != sz:
                try:
                    if hasher is not None and hashed_off == sz and off == sz:
                        hsh = hasher.copy().hexdigest()[:32]
                    else:
                        hsh = _sha256_file(p)
                    manifest_rows.append((_manifest_name(ring, path), sz, hsh, time.time(), ring_node))
                    manifest_shas[ring_key] = sz
                except Exception:
                    pass
        fresh_cells = cells
        if n_parsed > 0:
            known.update(fresh_cells)
        cells = known
        if phy_samples_by_node:
            local_node = get_local_node_id()
            sidecar_samples = None
            for nid, node_deque in phy_samples_by_node.items():
                if not node_deque:
                    continue
                node_samples = list(node_deque)
                step = max(1, len(node_samples) // 240)
                phy_rows.extend(node_samples[::step][-240:])
                if nid == local_node or local_node not in phy_samples_by_node:
                    sidecar_samples = node_samples
            if sidecar_samples:
                try:
                    leap_s = get_gps_utc_leap_seconds()
                    st["qc_offset"] = round(
                        sidecar_samples[-1][0] - os.path.getmtime(
                            os.path.join(RING, sorted(os.listdir(RING))[-1])), 1)
                    st["qc_timescale"] = "utc"
                    st["qc_leap_seconds"] = leap_s
                except Exception:
                    pass
                try:
                    sidecar_step = max(1, len(sidecar_samples) // 240)
                    tail = sidecar_samples[::sidecar_step][-180:]
                    atomic_write_json(PHY_F, {"ts": time.time(), "vals": [v for _, v, _ in tail],
                                              "last_rssi": sidecar_samples[-1][1],
                                              "n": len(sidecar_samples)})
                except Exception:
                    pass
        mib_total = sum(len(v) for v in mibs_by_node.values())
        if mib_total:
            all_mibs = []
            for node_mibs in mibs_by_node.values():
                mib_rows.extend((t, json.dumps(f), nid) for t, f, nid in node_mibs[-40:])
                all_mibs.extend(node_mibs)
            eutra_mibs = [m for m in all_mibs if m[1].get("rat") != "NB-IoT"]
            nb_mibs = [m for m in all_mibs if m[1].get("rat") == "NB-IoT"]
            mib_payload = {"ts": time.time()}
            if eutra_mibs:
                fp = eutra_mibs[-1][1]
                mib_payload["last"] = fp
                mib_payload["fps"] = [f for _, f, _ in eutra_mibs][-20:]
                if last_mib_cell is not None:
                    mib_payload["pci"] = last_mib_cell[0]
                    mib_payload["earfcn"] = last_mib_cell[1]
            if nb_mibs:
                fp_nb = nb_mibs[-1][1]
                mib_payload["last_nb"] = fp_nb
                mib_payload["fps_nb"] = [f for _, f, _ in nb_mibs][-20:]
                if last_nb_mib_cell is not None:
                    mib_payload["pci_nb"] = last_nb_mib_cell[0]
                    mib_payload["earfcn_nb"] = last_nb_mib_cell[1]
            atomic_write_json(MIB_F, mib_payload)
            for r in known.values():
                if r.get("rat") == "NB-IoT":
                    if nb_mibs:
                        r["mib"] = nb_mibs[-1][1]
                        r["mib_t"] = nb_mibs[-1][0]
                elif eutra_mibs:
                    r["mib"] = eutra_mibs[-1][1]
                    r["mib_t"] = eutra_mibs[-1][0]
        if pages:
            now_page = time.time()
            paging_rows = [
                (now_page, n_p, n_r, nid)
                for nid, (n_p, n_r) in pages_by_node.items()
                if n_p
            ]
            page_payload = {"ts": now_page, "pages": pages, "recs": page_recs}
            if nb_pages:
                page_payload["nb_pages"] = nb_pages
                page_payload["nb_recs"] = nb_page_recs
            atomic_write_json(PAGE_F, page_payload)
            for r in known.values():
                if r.get("rat") == "NB-IoT":
                    if nb_pages:
                        r["paging_win"] = nb_pages
                        r["paging_recs"] = nb_page_recs
                elif eutra_pages:
                    r["paging_win"] = eutra_pages
                    r["paging_recs"] = eutra_page_recs
        if n_parsed > 0 or mib_total or pages or not os.path.exists(CELLS_F):
            try:
                atomic_write_json(CELLS_F, list(known.values())[-200:])
            except Exception:
                pass
        if cells:
            latest = sorted(cells.values(), key=lambda r: r["t"], reverse=True)[:40]
        if n_parsed > 0 and fresh_cells:
            now_cells = time.time()
            cells_rows = []
            for nid, node_cells in fresh_cells_by_node.items():
                if not node_cells:
                    continue
                fresh_latest = sorted(node_cells.values(), key=lambda r: r["t"], reverse=True)[:40]
                cells_rows.append((now_cells, cur_sim, json.dumps(fresh_latest), nid))
        try:
            flushed = _flush_rfdb(sib1_rows=sib1_rows, manifest_rows=manifest_rows,
                                  phy_rows=phy_rows, mib_rows=mib_rows,
                                  paging_rows=paging_rows, cells_rows=cells_rows)
            st["offsets"].update(pending_offsets)
            if flushed and manifest_shas:
                st.setdefault("sha", {}).update(manifest_shas)
        except Exception as e:
            db_err = str(e)
            print("db_err", e, file=sys.stderr)
        save_state(st)
    except Exception as e:
        decode_err = str(e)
        st = None
        cells = {}
        latest = []
        n_parsed = -1
        mib_total = 0
        pages = 0
        print("decode_err", e, file=sys.stderr)
    if cells:
        upd = {"state": "DIAG_SIB_LIVE", "cells": latest,
               "ts": time.strftime("%FT%T%z"), "rrc_logs_total": n_parsed,
               "mib_obs": mib_total, "paging_win": pages,
               "diag_decode_ts": time.time()}
    else:
        upd = {"state": "DIAG_SILENT", "cells": [],
               "ts": time.strftime("%FT%T%z"), "rrc_logs_total": n_parsed,
               "diag_decode_ts": time.time()}
    # merge into lte_state.json written by lte_watch; do not clobber its fields
    def _merge_lte_state(ls):
        if not isinstance(ls, dict):
            ls = {}
        if ls.get("diag_decode_ts", 0) and n_parsed == 0 and not mib_total and not pages:
            ls.setdefault("sim", cur_sim)
            return ls  # nothing new decoded; keep prior decoded fields
        ls.update(upd)
        ls.setdefault("sim", cur_sim)
        return ls
    atomic_update_json(LTE_STATE, _merge_lte_state, default=dict)
    print(json.dumps({"rrc_parsed": n_parsed, "cells": len(cells),
                      "mibs": mib_total, "pages": pages}))
    err_msg = None
    if decode_err is not None:
        err_msg = "decode_err: " + decode_err
    elif db_err is not None:
        err_msg = "db_err: " + db_err
    return {
        "ok": err_msg is None,
        "busy": False,
        "db_err": db_err,
        "decode_err": decode_err,
        "err": err_msg,
        "rrc_parsed": n_parsed,
        "cells": len(cells),
        "mibs": mib_total,
        "pages": pages,
    }

def loop():
    print("pycrate_ready:", ensure_pycrate(), flush=True)
    while True:
        try:
            decode_once()
        except Exception as e:
            print("loop_err", e, file=sys.stderr, flush=True)
        time.sleep(120)

if __name__ == "__main__":
    if "--once" in sys.argv:
        ensure_pycrate()
        sys.exit(_exit_code_for_result(decode_once()))
    else:
        loop()
