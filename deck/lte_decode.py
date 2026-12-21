#!/usr/bin/env python3
# lte_decode.py — DLF -> SIB1 cell facts -> rf.db cells + lte_state.json
# Parses native DLF (12B log headers), handles LOG_LTE_RRC_OTA_MSG_LOG_C (0xB0C0),
# decodes BCCH-DL-SCH SIBs with pycrate. Live data only; no fabrication.
import collections, errno, fcntl, hashlib, hmac, importlib, json, ntpath, os, re, shutil, stat, struct, subprocess, sys, tempfile, threading, time
import sqlite3

PYLIBS_DIR = "/root/deck/pylibs"

for p in (os.path.dirname(os.path.abspath(__file__)), PYLIBS_DIR):
    if p and p not in sys.path:
        sys.path.insert(0, p)

from state_io import atomic_update_json, atomic_write_json

RINGS = ["/root/deck/lte/usb_ring", "/root/deck/lte/ring"]
RING = RINGS[-1]

PYCRATE_WHEEL_CANDIDATES = (
    "pycrate-0.8.1-py2.py3-none-any.whl",
    "pycrate.whl",
)
PYCRATE_MAX_WHEEL_BYTES = 25 * 1024 * 1024
PYCRATE_MAX_EXTRACTED_BYTES = 128 * 1024 * 1024
PYCRATE_MAX_ARCHIVE_MEMBERS = 4096
PYCRATE_HTTP_TIMEOUT = 20
# Pinned SHA-256 digest(s) for verified pycrate wheels (pycrate-0.7.11 from qcsuper/uv.lock).
# Operators can override with PYCRATE_WHEEL_SHA256 (comma/whitespace-separated 64-hex digests).
PYCRATE_WHEEL_SHA256_ALLOWLIST = frozenset(
    {
        "2f4169b132aad12693c628fe4a373d8ad35e52f9e8289edf8c7c30d1ed2386b3",
    }
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _manifest_name(ring, path):
    if os.path.basename(os.path.normpath(ring)) == "usb_ring":
        return "usb__" + path
    return path


def _allowed_pycrate_sha256():
    """Return allowed lowercase SHA-256 digests, failing closed on malformed env override."""
    override = os.environ.get("PYCRATE_WHEEL_SHA256", "").strip()
    if override:
        raw_items = [tok for tok in re.split(r"[\s,]+", override) if tok]
        if not raw_items or any(not _SHA256_HEX_RE.match(tok) for tok in raw_items):
            print(
                "pycrate_bootstrap_err: invalid PYCRATE_WHEEL_SHA256 override",
                file=sys.stderr,
                flush=True,
            )
            return frozenset()
        return frozenset(tok.lower() for tok in raw_items)
    return frozenset(
        tok.lower() for tok in PYCRATE_WHEEL_SHA256_ALLOWLIST if _SHA256_HEX_RE.match(tok)
    )


def _resolve_within_target(dest_real, *parts):
    """Return resolved path strictly within dest_real, or raise ValueError."""
    candidate = os.path.join(dest_real, *parts)
    real_candidate = os.path.realpath(candidate)
    try:
        if (
            os.path.commonpath([dest_real, real_candidate]) != dest_real
            or real_candidate == dest_real
        ):
            raise ValueError(f"Path escapes target directory: {candidate!r}")
    except ValueError as exc:
        raise ValueError(f"Path escapes target directory: {candidate!r}") from exc
    return real_candidate


def _safe_extract_wheel(
    wheel_path,
    dest_dir,
    max_bytes=PYCRATE_MAX_EXTRACTED_BYTES,
    max_members=PYCRATE_MAX_ARCHIVE_MEMBERS,
):
    """Extract a zip/wheel member-by-member, rejecting ZipSlip, symlinks, and zip bombs."""
    import zipfile

    os.makedirs(dest_dir, exist_ok=True)
    real_dest = os.path.realpath(dest_dir)
    total_extracted = 0

    with zipfile.ZipFile(wheel_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > max_members:
            raise ValueError(
                f"Archive member count {len(infos)} exceeds limit {max_members}"
            )
        for info in infos:
            name = info.filename
            if not name or "\x00" in name or "\\" in name:
                raise ValueError(f"Unsafe zip member name: {name!r}")
            drive, _ = ntpath.splitdrive(name)
            if drive or name.startswith("/") or os.path.isabs(name):
                raise ValueError(f"Absolute zip member path rejected: {name!r}")

            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise ValueError(f"Symlink zip member rejected: {name!r}")
            file_type = stat.S_IFMT(mode)
            if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise ValueError(f"Special file zip member rejected: {name!r}")

            raw_parts = name.rstrip("/").split("/")
            if any(part == ".." for part in raw_parts):
                raise ValueError(f"Path traversal zip member rejected: {name!r}")
            parts = [part for part in raw_parts if part and part != "."]

            if info.is_dir():
                if not parts:
                    continue
                target_dir = _resolve_within_target(real_dest, *parts)
                os.makedirs(target_dir, exist_ok=True)
                continue

            if not parts:
                raise ValueError(f"Invalid empty zip member path: {name!r}")

            if info.file_size < 0 or total_extracted + info.file_size > max_bytes:
                raise ValueError(
                    f"Declared extracted size exceeds limit {max_bytes}: {name!r}"
                )

            target_path = _resolve_within_target(real_dest, *parts)
            parent_dir = os.path.dirname(target_path)
            os.makedirs(parent_dir, exist_ok=True)
            real_parent = os.path.realpath(parent_dir)
            if os.path.commonpath([real_dest, real_parent]) != real_dest:
                raise ValueError(f"Parent directory escapes target: {name!r}")

            with zf.open(info, "r") as src, open(target_path, "wb") as dst:
                while True:
                    remaining = max_bytes - total_extracted
                    chunk = src.read(min(65536, remaining + 1))
                    if not chunk:
                        break
                    total_extracted += len(chunk)
                    if total_extracted > max_bytes:
                        raise ValueError(
                            f"Extracted wheel size exceeds limit {max_bytes}"
                        )
                    dst.write(chunk)


def _install_staged_dir(src_dir, dest_dir):
    """Copy validated staged files into dest_dir with strict path containment."""
    os.makedirs(dest_dir, exist_ok=True)
    real_dest = os.path.realpath(dest_dir)
    real_src = os.path.realpath(src_dir)

    for root, dirs, files in os.walk(real_src, followlinks=False):
        rel_root = os.path.relpath(root, real_src)
        rel_parts = [] if rel_root == "." else rel_root.split(os.sep)

        for dname in dirs:
            dpath = os.path.join(root, dname)
            if os.path.islink(dpath):
                raise ValueError(f"Refusing symlink directory in stage: {dname!r}")
            target_dir = _resolve_within_target(real_dest, *rel_parts, dname)
            os.makedirs(target_dir, exist_ok=True)

        for fname in files:
            fpath = os.path.join(root, fname)
            if os.path.islink(fpath):
                raise ValueError(f"Refusing symlink file in stage: {fname!r}")
            target_file = _resolve_within_target(real_dest, *rel_parts, fname)
            if os.path.islink(target_file):
                raise ValueError(f"Refusing to overwrite symlink target: {target_file!r}")
            os.makedirs(os.path.dirname(target_file), exist_ok=True)
            tmp_target = f"{target_file}.tmp.{os.getpid()}"
            try:
                shutil.copyfile(fpath, tmp_target)
                os.replace(tmp_target, target_file)
            except Exception:
                try:
                    os.unlink(tmp_target)
                except OSError:
                    pass
                raise


def ensure_pycrate():
    try:
        import pycrate_lte  # noqa
        return True
    except Exception:
        pass

    from usb_pull import _build_url, _open_authenticated, _read_bounded, load_token

    token = load_token()
    if not token:
        print(
            "pycrate_bootstrap_err: missing or untrusted USB pull token",
            file=sys.stderr,
            flush=True,
        )
        return False

    allowed_digests = _allowed_pycrate_sha256()
    if not allowed_digests:
        print(
            "pycrate_bootstrap_err: no pinned pycrate SHA-256 digests configured",
            file=sys.stderr,
            flush=True,
        )
        return False

    for name in PYCRATE_WHEEL_CANDIDATES:
        stage_dir = None
        try:
            url = _build_url(name)
            resp = _open_authenticated(url, token, timeout=PYCRATE_HTTP_TIMEOUT)
            with resp:
                data = _read_bounded(resp, PYCRATE_MAX_WHEEL_BYTES)

            digest = hashlib.sha256(data).hexdigest()
            if not any(hmac.compare_digest(digest, exp) for exp in allowed_digests):
                print(
                    f"pycrate_bootstrap_err: {name}: sha256 mismatch ({digest})",
                    file=sys.stderr,
                    flush=True,
                )
                continue

            stage_dir = tempfile.mkdtemp(prefix="pycrate_stage_")
            wheel_path = os.path.join(stage_dir, "pycrate.whl")
            extract_dir = os.path.join(stage_dir, "extract")
            with open(wheel_path, "wb") as wf:
                wf.write(data)
            _safe_extract_wheel(
                wheel_path,
                extract_dir,
                max_bytes=PYCRATE_MAX_EXTRACTED_BYTES,
                max_members=PYCRATE_MAX_ARCHIVE_MEMBERS,
            )
            _install_staged_dir(extract_dir, PYLIBS_DIR)

            if PYLIBS_DIR and PYLIBS_DIR not in sys.path:
                sys.path.insert(0, PYLIBS_DIR)
            importlib.invalidate_caches()
            import pycrate_lte  # noqa
            return True
        except Exception as exc:
            print(
                f"pycrate_bootstrap_err: {name}: {exc}",
                file=sys.stderr,
                flush=True,
            )
            continue
        finally:
            if stage_dir:
                shutil.rmtree(stage_dir, ignore_errors=True)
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
            CH_PCCH: "PCCH", CH_CCCH: "DL_CCCH", CH_DL_DCCH: "DL_DCCH"}

# Qualcomm 0xB0C0 LTE RRC OTA channel tables matching qcsuper
# (deck/lte/qcsuper/src/qcsuper/protocol/log_types.py & modules/pcap_dump.py)
_LTE_CH_NB = {
    45: "BCCH_BCH",
    46: "BCCH_DL_SCH",
    47: "PCCH",
    48: "DL_CCCH",
    49: "DL_DCCH",
    50: "UL_CCCH",
    52: "UL_DCCH",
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
_LTE_CH_TABLE_V14 = {**_LTE_CH_TABLE_V9, **_LTE_CH_V14}
_LTE_CH_TABLE_V19 = {**_LTE_CH_TABLE_V9, **_LTE_CH_V19}
_LTE_CH_TABLE_V0 = {**_LTE_CH_TABLE_V9, **_LTE_CH_V0}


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
    if not isinstance(val, dict):
        return 0
    c1 = _choice_get(val.get("message"), "c1")
    p = _choice_get(c1, "paging")
    if not isinstance(p, dict):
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
    if chtype in (254, 255):
        return None
    body = payload[off + hsz: off + hsz + ln]
    return phy, freq, sfn, chtype, body, ev


def dispatch_rrc_ota(body, qc_ts_raw, now=None, adec_fn=None, dl_sch_fn=None):
    """Parse and strictly dispatch a 0xB0C0 LTE RRC OTA frame by resolved logical channel."""
    pr = parse_ext(body)
    if not pr:
        return None
    phy, freq, sfn, chtype, msg, ev = pr
    ch_name = resolve_lte_channel(ev, chtype)
    if ch_name is None:
        return None
    if now is None:
        now = time.time()
    if adec_fn is None:
        adec_fn = _adec
    if dl_sch_fn is None:
        dl_sch_fn = dl_sch_facts
    rec = {"pci": phy, "earfcn": freq, "src": "diag", "ch": ch_name, "t": now}
    mib_obs = None
    pages = 0
    page_recs = 0
    sib1_row = None
    if msg:
        if ch_name == "BCCH_BCH":
            v = adec_fn("BCCH_BCH_Message", msg, 2)
            if v:
                mfp = mib_facts(v)
                if mfp:
                    mib_obs = (qc_ts(qc_ts_raw), mfp)
        elif ch_name == "PCCH":
            v = adec_fn("PCCH_Message", msg, 2)
            if v:
                pages = 1
                page_recs = page_count(v)
        elif ch_name == "BCCH_DL_SCH":
            f2 = dl_sch_fn(msg)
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

def _sha256_file(path, chunk_size=65536):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_size), b""):
            h.update(chunk)
    return h.hexdigest()[:32]

_RFDB_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS sib1(ts REAL,pci INTEGER,earfcn INTEGER,data TEXT)",
    "CREATE TABLE IF NOT EXISTS ring_manifest(path TEXT PRIMARY KEY,size INTEGER,sha TEXT,ts REAL)",
    "CREATE INDEX IF NOT EXISTS idx_ring_manifest_ts ON ring_manifest(ts)",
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
                            phy_samples.append((qc_ts(q), rssi))
                    if lt == LOG_PCCH_V9:
                        v = _adec("PCCH_Message", body, 2)
                        if v:
                            pages += 1
                            page_recs += page_count(v)
                    if lt == LOG_RRC_OTA and len(body) == ln - 12:
                        dispatched = dispatch_rrc_ota(body, struct.unpack("<Q", h[4:12])[0])
                        if dispatched:
                            if dispatched["mib"] is not None:
                                mibs.append(dispatched["mib"])
                            pages += dispatched["pages"]
                            page_recs += dispatched["page_recs"]
                            if dispatched["sib1_row"] is not None:
                                sib1_rows.append(dispatched["sib1_row"])
                            cells[(dispatched["phy"], dispatched["freq"])] = dispatched["rec"]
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
                    manifest_rows.append((_manifest_name(ring, path), sz, hsh, time.time()))
                    manifest_shas[ring_key] = sz
                except Exception:
                    pass
        fresh_cells = cells
        if n_parsed > 0:
            known.update(fresh_cells)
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
        if n_parsed > 0 or mibs or pages or not os.path.exists(CELLS_F):
            try:
                atomic_write_json(CELLS_F, list(known.values())[-200:])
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
            db_err = str(e)
            print("db_err", e, file=sys.stderr)
        save_state(st)
    except Exception as e:
        decode_err = str(e)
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
        "mibs": len(mibs),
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
