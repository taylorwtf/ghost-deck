"""CSV, GeoJSON, alert, and ring-vault export helpers for Ghost Deck."""

from contextlib import closing
import hashlib
import json
import os
import sqlite3

from . import config
from .logging_util import RateLimitedLogger
from .telemetry import acks_get

_LOG = RateLimitedLogger("deck.exports", interval=60.0)


def vault(n=40):
    out = []
    try:
        with closing(config.s2_db()) as c:
            for path, size, sha, ts in c.execute(
                "select path,size,sha,ts from ring_manifest order by ts desc limit ?", (n,)
            ):
                out.append({"name": path, "size": size, "sha": sha, "ts": ts})
    except sqlite3.Error as exc:
        _LOG.warning("vault.query", exc)
    return out


def vault_verify(name, expect):
    fp = None
    for d in (config.RING_DIR, config.USB_RING):
        p = os.path.join(d, name)
        if os.path.exists(p):
            fp = p
            break
    if not fp:
        return {"ok": False, "err": "missing", "name": name}
    with open(fp, "rb") as fh:
        blob = fh.read()
    h = hashlib.sha256(blob).hexdigest()
    m = hashlib.md5(blob).hexdigest()
    ok = (expect == h) or (expect == h[:32]) or (expect == m)
    return {"ok": ok, "sha": h, "name": name}


def alerts_export():
    out = {"alerts": [], "acks": acks_get()}
    try:
        with open("/data/local/alerts.jsonl", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out["alerts"].append(json.loads(line))
                except json.JSONDecodeError as exc:
                    _LOG.debug("alerts_export.line", exc)
    except OSError as exc:
        _LOG.debug("alerts_export.open", exc)
    out["sha256"] = hashlib.sha256(json.dumps(out, sort_keys=True).encode()).hexdigest()
    return out


def csv_export(table):
    try:
        with closing(config.s2_db()) as c:
            cur = c.execute("select * from %s" % table)
            cols = [d[0] for d in cur.description]
            lines = [",".join(cols)]
            for r in cur:
                lines.append(",".join(str(x).replace(",", ";") for x in r))
            return "\n".join(lines)
    except sqlite3.Error as e:
        _LOG.warning("csv_export", e, context=table)
        return "# export unavailable: %s" % e


def geojson_export():
    try:
        with closing(config.s2_db()) as c:
            feats = []
            for ts, lat, lon, alt, sats, cn0 in c.execute("select * from gnss"):
                feats.append(
                    {
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [lon, lat]},
                        "properties": {"ts": ts, "alt": alt, "sats": sats, "cn0": cn0},
                    }
                )
            return json.dumps(
                {
                    "type": "FeatureCollection",
                    "features": feats,
                    "meta": {"note": "coordinates only from live GNSS fixes; empty until fix feed exists"},
                }
            )
    except sqlite3.Error as e:
        _LOG.warning("geojson_export", e)
        return json.dumps({"type": "FeatureCollection", "features": [], "meta": {"err": str(e)}})


def list_exports(base="/data/adb/edge-core/export"):
    out = []
    for d in sorted(os.listdir(base), reverse=True):
        if not os.path.isdir(os.path.join(base, d)):
            continue
        m = {}
        try:
            with open(os.path.join(base, d, "manifest.json"), "r", encoding="utf-8") as fh:
                m = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            _LOG.debug("list_exports.manifest", exc, context=d)
        out.append({"dir": d, "tables": m})
    return {"exports": out[:20]}


def read_export_file(directory, table, base="/data/adb/edge-core/export"):
    okd = directory and all(c.isalnum() or c in "_-" for c in directory)
    okt = table and all(c.isalnum() or c in "_-" for c in table)
    if not (okd and okt):
        return None
    fp = os.path.join(base, directory, f"{table}.csv")
    with open(fp, "rb") as fh:
        return fh.read()
