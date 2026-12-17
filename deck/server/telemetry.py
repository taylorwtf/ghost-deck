"""System and RF SQLite telemetry queries for Ghost Deck."""

import collections
from contextlib import closing
import glob
import json
import os
import re
import socket
import sqlite3
import subprocess
import time

from . import config
from .logging_util import RateLimitedLogger

_LOG = RateLimitedLogger("deck.telemetry", interval=60.0)


def cpu_snapshot():
    cores = []
    try:
        with open("/proc/stat", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith("cpu"):
                    f = list(map(int, line.split()[1:]))
                    cores.append((line.split()[0], f[3] + f[4], sum(f)))  # idle+iowait, total
    except (OSError, ValueError, IndexError) as exc:
        _LOG.warning("cpu_snapshot", exc, context="/proc/stat")
    return cores


PREV = {"cores": cpu_snapshot()}


def thermal_zones():
    out = []
    for z in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
        t = config.rd(f"{z}/temp")
        typ = config.rd(f"{z}/type", os.path.basename(z))
        if not (t and t.lstrip("-").isdigit()):
            continue
        v = int(t)
        if typ.startswith("tsens"):
            v /= 10.0  # msm tsens: deci-degrees
        elif typ in ("xo_therm", "xo_therm_buf", "case_therm"):
            v /= 1.0  # whole degrees
        elif typ.startswith("pa_therm"):
            continue  # unconnected on this board
        else:
            v /= 1000.0  # bms/pmu/charger: milli-degrees
        if 0 < v < 90:
            out.append({"zone": typ, "c": round(v, 1)})
    return out


def zram_stats():
    mm = config.rd(f"{config.Z}/mm_stat")
    if not mm:
        return None
    orig, compr, same, mem_used, max_used = map(int, mm.split()[:5])
    return {
        "orig_mb": orig >> 20,
        "compr_mb": compr >> 20,
        "same_pages": same,
        "used_mb": mem_used >> 20,
        "ratio": round(orig / max(compr + same, 1), 2),
    }


def battery():
    d = {
        k: config.rd(f"{config.B}/{k}")
        for k in ("capacity", "voltage_now", "current_now", "temp", "status", "charge_full")
    }
    try:
        d["mW"] = int(int(d["current_now"]) * int(d["voltage_now"]) / 1e9)  # uV*uA -> mW
    except (TypeError, ValueError) as exc:
        _LOG.debug("battery.mW", exc)
        d["mW"] = None
    try:
        with open(f"{config.SENT}/guard.state", "r", encoding="utf-8", errors="replace") as f:
            d["guard"] = f.read().split()[0]
    except (OSError, IndexError) as exc:
        _LOG.debug("battery.guard", exc)
        d["guard"] = config.STATE["guard"]
    return d


def wifi():
    try:
        with open("/proc/net/wireless", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.startswith("wlan"):
                    continue
                nums = line.split(":")[-1].split()
                if len(nums) >= 3:
                    return {"link": float(nums[0]), "rssi": float(nums[1])}
    except (OSError, ValueError) as exc:
        _LOG.debug("wifi.proc", exc)
    # ns fallback: binder path works everywhere
    try:
        out = subprocess.run(
            ["/system/bin/dumpsys", "wifi"], capture_output=True, text=True, timeout=4
        ).stdout
        m = (
            re.search(r"rssi\[(-?\d+)\]", out)
            or re.search(r"\blevel:\s*(-?\d+),", out)
            or re.search(r"Level:\s*(-?\d+)", out)
        )
        if m:
            return {"link": None, "rssi": int(m.group(1))}
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        _LOG.debug("wifi.dumpsys", exc)
    return {}


def ips():
    try:
        out = subprocess.run(["ip", "-4", "addr", "show", "wlan0"], capture_output=True, text=True).stdout
        return re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", out)
    except (OSError, subprocess.SubprocessError) as exc:
        _LOG.debug("ips", exc)
        return []


def sshd_up():
    try:
        for p in os.listdir("/proc"):
            if p.isdigit():
                try:
                    with open(f"/proc/{p}/cmdline", "rb") as fh:
                        if "sshd" in fh.read().decode("utf8", "ignore"):
                            return True
                except OSError as exc:
                    _LOG.debug("sshd_up.proc", exc, context=p)
    except OSError as exc:
        _LOG.warning("sshd_up.listdir", exc)
    return False


def acks_get():
    try:
        with open(config.ACKS_FILE, "r", encoding="utf-8") as fh:
            return json.loads(fh.read())
    except (OSError, json.JSONDecodeError) as exc:
        _LOG.debug("acks_get", exc, context=config.ACKS_FILE)
        return {}


def field_prov():
    d = {"fix_n": 0, "nofix_n": 0, "streak": 0, "last_fix_ts": None}
    try:
        with open("/data/local/gnss.jsonl", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    j = json.loads(line)
                except json.JSONDecodeError as exc:
                    _LOG.debug("field_prov.gnss_line", exc)
                    continue
                if j.get("fix"):
                    d["fix_n"] += 1
                    d["streak"] = 0
                    d["last_fix_ts"] = j.get("ts")
                else:
                    d["nofix_n"] += 1
                    d["streak"] += 1
    except OSError as exc:
        _LOG.debug("field_prov.gnss", exc)
    try:
        with open("/data/local/linux/root/deck/lte/ring_manifest.txt", "r", encoding="utf-8", errors="replace") as fh:
            d["ring_n"] = sum(1 for _ in fh)
    except OSError as exc:
        _LOG.debug("field_prov.ring_manifest", exc)
        try:
            with closing(config.s2_db()) as c:
                d["ring_n"] = c.execute("select count(*) from ring_manifest").fetchone()[0]
        except sqlite3.Error as db_exc:
            _LOG.debug("field_prov.ring_db", db_exc)
            d["ring_n"] = -1
    try:
        d["talk_n"] = len([f for f in os.listdir("/data/local/talk") if f.endswith(".wav")])
    except OSError as exc:
        _LOG.debug("field_prov.talk", exc)
        d["talk_n"] = -1
    try:
        with open("/data/local/alerts.jsonl", "r", encoding="utf-8", errors="replace") as fh:
            d["alerts_n"] = sum(1 for _ in fh)
    except OSError as exc:
        _LOG.debug("field_prov.alerts", exc)
        d["alerts_n"] = -1
    return d


def estate():
    d = {"ts": time.time()}
    try:
        d["battery_pct"] = int(config.rd("/sys/class/power_supply/battery/capacity", -1))
    except (TypeError, ValueError) as exc:
        _LOG.debug("estate.battery", exc)
        d["battery_pct"] = -1
    try:
        d["usb_online"] = config.rd("/sys/class/power_supply/usb/online", "0").strip()
    except AttributeError as exc:
        _LOG.debug("estate.usb", exc)
        d["usb_online"] = "0"
    names = {
        "deck_server": "deck_server.py",
        "rf_collector": "rf_collector.py",
        "lte_watch": "lte/lte_watch.py",
        "lte_decode": "lte_decode.py",
        "usb_pull": "usb_pull.py",
        "gnss_log": "gnss_log.py",
        "talk_ptt": "talk_ptt.py",
        "watchdog": "deck_watchdog.sh",
        "ble_poll": "ble_poll.sh",
    }
    alive = {k: 0 for k in names}
    try:
        for p in os.listdir("/proc"):
            if not p.isdigit():
                continue
            try:
                with open("/proc/" + p + "/cmdline", "rb") as fh:
                    c = fh.read().replace(b"\x00", b" ").decode("utf-8", "ignore")
            except OSError as exc:
                _LOG.debug("estate.proc", exc, context=p)
                continue
            for k, v in names.items():
                if v in c:
                    alive[k] += 1
    except OSError as exc:
        _LOG.warning("estate.listdir_proc", exc)
    d["daemons"] = alive
    d["daemons_up"] = sum(1 for v in alive.values() if v > 0)
    d["daemons_total"] = len(names)
    try:
        d["rfdb_bytes"] = os.path.getsize(config.RFDB)
    except OSError as exc:
        _LOG.debug("estate.rfdb_bytes", exc, context=config.RFDB)
        d["rfdb_bytes"] = -1
    try:
        st = os.statvfs("/data")
        d["data_free_mb"] = (st.f_bavail * st.f_frsize) // 1048576
    except OSError as exc:
        _LOG.debug("estate.statvfs", exc)
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as fh:
            d["uptime_s"] = float(fh.read().split()[0])
    except (OSError, ValueError, IndexError) as exc:
        _LOG.debug("estate.uptime", exc)
    try:
        with open("/data/local/alerts.jsonl", "r", encoding="utf-8", errors="replace") as fh:
            d["alerts_n"] = sum(1 for _ in fh)
    except OSError as exc:
        _LOG.debug("estate.alerts", exc)
        d["alerts_n"] = -1
    try:
        with open("/data/local/estate_mac.json", "r", encoding="utf-8") as fh:
            d["mac"] = json.loads(fh.read())
    except (OSError, json.JSONDecodeError) as exc:
        _LOG.debug("estate.mac", exc)
        d["mac"] = None
    return d


def heat(hours=6, bucket=300):
    now = time.time()
    t0 = now - hours * 3600
    rows = []
    try:
        with closing(config.s2_db()) as c:
            rows = c.execute(
                "select r.ts, w.chan, r.key from rssi_hist r "
                "join wifi w on w.bssid = substr(r.key,3) "
                "where r.ts > ?",
                (t0,),
            ).fetchall()
    except sqlite3.Error as exc:
        _LOG.warning("heat.query", exc)
        rows = []
    chans = sorted(set(r[1] for r in rows if r[1] is not None))
    nb = max(1, int(hours * 3600 / bucket))
    seen = {}
    for ts, chan, key in rows:
        if chan is None:
            continue
        b = min(nb - 1, max(0, int((ts - t0) / bucket)))
        seen.setdefault((chan, b), set()).add(key)
    grid = {chan: [len(seen.get((chan, b), ())) for b in range(nb)] for chan in chans}
    return {"ts": now, "t0": t0, "bucket": bucket, "chans": chans, "grid": grid}


def atlas(n=24):
    out = []
    try:
        with closing(config.s2_db()) as c:
            rows = c.execute(
                "select bssid,ssid,chan,mhz,rssi,first,last from wifi order by last desc limit ?",
                (n,),
            ).fetchall()
            labels = dict((k, t) for k, t in c.execute("select key,txt from notes"))
            hist = dict((k, cnt) for k, cnt in c.execute("select key,count(*) from rssi_hist group by key"))
            sight = {}
            for (mac,) in c.execute("select data from events where kind='NEW_BSSID'"):
                sight[mac] = sight.get(mac, 0) + 1
            for r in rows:
                b = r[0]
                out.append(
                    {
                        "bssid": b,
                        "oui": b[:8].upper(),
                        "ssid": r[1],
                        "chan": r[2],
                        "mhz": r[3],
                        "rssi": r[4],
                        "first": r[5],
                        "last": r[6],
                        "dwell_s": int(r[6] - r[5]),
                        "hist_n": hist.get("w:" + b, 0),
                        "sight_n": sight.get(b, 0),
                        "label": labels.get("w:" + b, ""),
                    }
                )
            wset = set(r[0] for r in rows)
            for mac, cnt in sorted(sight.items(), key=lambda kv: -kv[1])[:12]:
                if mac in wset:
                    continue
                out.append(
                    {
                        "bssid": mac,
                        "oui": mac[:8].upper(),
                        "ssid": "",
                        "chan": None,
                        "mhz": None,
                        "rssi": None,
                        "first": None,
                        "last": None,
                        "dwell_s": 0,
                        "hist_n": 0,
                        "sight_n": cnt,
                        "label": "",
                        "probe_only": 1,
                    }
                )
    except sqlite3.Error as exc:
        _LOG.warning("atlas.query", exc)
    return out


def lte_truth(hours=24):
    out = {"hours": hours}
    try:
        with closing(config.s2_db()) as c:
            now = time.time()
            t0 = now - hours * 3600
            rows = c.execute("select ts,sim,data from cells where ts>? order by ts", (t0,)).fetchall()
            per = {}
            sim = None
            sim_ts = None
            for ts, s_, data in rows:
                if s_:
                    sim = s_
                    sim_ts = ts
                try:
                    recs = json.loads(data)
                except (TypeError, json.JSONDecodeError) as exc:
                    _LOG.debug("lte_truth.cells_json", exc)
                    recs = []
                for r in recs:
                    k = str(r.get("pci"))
                    e = per.setdefault(k, {"pci": r.get("pci"), "earfcn": r.get("earfcn"), "hits": []})
                    e["hits"].append(ts)
                    if r.get("earfcn"):
                        e["earfcn"] = r.get("earfcn")
            cells = []
            for k, e in sorted(per.items(), key=lambda kv: -len(kv[1]["hits"]))[:10]:
                cells.append(
                    {
                        "pci": e["pci"],
                        "earfcn": e["earfcn"],
                        "n": len(e["hits"]),
                        "first": e["hits"][0],
                        "last": e["hits"][-1],
                    }
                )
            out["cells"] = cells
            out["sim"] = sim
            out["sim_ts"] = sim_ts
            mib = c.execute("select ts,json from mib order by ts desc limit 1").fetchone()
            out["mib"] = json.loads(mib[1]) if mib else None
            out["mib_ts"] = mib[0] if mib else None
    except (sqlite3.Error, json.JSONDecodeError) as exc:
        _LOG.warning("lte_truth.query", exc)
    return out


def telemetry():
    cur = cpu_snapshot()
    per = []
    for (name, idle, tot), (p_name, p_idle, p_tot) in zip(cur[1:], PREV["cores"][1:]):
        dt = tot - p_tot
        di = idle - p_idle
        n = int(name[3:])
        per.append(
            {
                "core": n,
                "load": round(100 * (1 - di / dt), 1) if dt > 0 else 0.0,
                "mhz": int(config.rd(f"/sys/devices/system/cpu/cpu{n}/cpufreq/scaling_cur_freq", 0)) // 1000,
            }
        )
    PREV["cores"] = cur
    mem = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                k, v = line.split(":")[0], int(line.split()[1])
                if k in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                    mem[k] = v >> 10
    except (OSError, ValueError, IndexError) as exc:
        _LOG.warning("telemetry.meminfo", exc)
    uptime_str = "0h0m"
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as fh:
            u = float(fh.read().split()[0])
            uptime_str = f"{int(u) // 3600}h{int(u) % 3600 // 60}m"
    except (OSError, ValueError, IndexError) as exc:
        _LOG.warning("telemetry.uptime", exc)
    with config.LOCK:
        return {
            "ts": time.time(),
            "utc": time.strftime("%H:%M:%S", time.gmtime()),
            "tz": time.strftime("%H:%M:%S %Z", time.localtime()),
            "cpu": per,
            "gov": config.rd("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor"),
            "load": config.rd("/proc/loadavg"),
            "mem": mem,
            "zram": zram_stats(),
            "thermal": thermal_zones(),
            "battery": battery(),
            "wifi": wifi(),
            "ips": ips(),
            "minfree": config.rd("/sys/module/lowmemorykiller/parameters/minfree"),
            "nproc": len([x for x in os.listdir("/proc") if x.isdigit()]),
            "uptime": uptime_str,
            "sshd": sshd_up(),
            "hb_ok": config.STATE["hb_ok"],
            "hb_ms": config.STATE["hb_ms"],
            "events": list(config.STATE["last_evt"]),
        }


def heartbeat_loop():
    while True:
        try:
            with socket.socket() as s:
                s.settimeout(2)
                t0 = time.time()
                s.connect(config.HEARTBEAT_TARGET)
            config.STATE["hb_ms"] = round((time.time() - t0) * 1000, 1)
            config.STATE["hb_ok"] = True
        except OSError as exc:
            _LOG.debug("heartbeat_loop", exc, context=str(config.HEARTBEAT_TARGET))
            config.STATE["hb_ok"] = False
            config.STATE["hb_ms"] = None
        time.sleep(10)


def tail_logs():
    lines = []
    for f in config.LOGTAIL:
        try:
            with open(f, "r", encoding="utf-8", errors="replace") as fh:
                lines += fh.readlines()[-30:]
        except OSError as exc:
            _LOG.debug("tail_logs", exc, context=f)
    return lines[-60:]


def actlog_tail(limit=30):
    out = []
    try:
        with open("/data/local/actlog.jsonl", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except json.JSONDecodeError as exc:
                        _LOG.debug("actlog_tail.line", exc)
    except OSError as exc:
        _LOG.debug("actlog_tail.open", exc)
    return out[-limit:]


def wifi_rows(n=24):
    try:
        with closing(config.s2_db()) as c:
            return [
                dict(zip(("bssid", "ssid", "chan", "mhz", "rssi", "cipher", "vendor", "first", "last"), r))
                for r in c.execute(
                    "select bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last from wifi order by last desc limit ?",
                    (n,),
                )
            ]
    except sqlite3.Error as exc:
        _LOG.warning("wifi_rows", exc)
        return []


def ring_files():
    out = []
    for d, pre in ((config.RING_DIR, ""), (config.USB_RING, "usb__")):
        for p in sorted(glob.glob(d + "/*")):
            if os.path.basename(p).endswith((".pcap", ".dlf")):
                try:
                    out.append({"name": pre + os.path.basename(p), "size": os.path.getsize(p)})
                except OSError as exc:
                    _LOG.debug("ring_files.getsize", exc, context=p)
    out.sort(key=lambda r: r["name"])
    return out[-40:]


def hist_bundle():
    now_s = time.time()
    out = {"phy": [], "cellcounts": [], "events": []}
    try:
        with closing(config.s2_db()) as c:
            rows = c.execute(
                "select ts,rssi from phy where ts>? order by ts",
                (now_s - 86400,),
            ).fetchall()
            step = max(1, len(rows) // 400)
            out["phy"] = [[int(a), b] for a, b in rows[::step][-400:]]
            seen_hours = collections.defaultdict(set)
            for ts, sim, data in c.execute(
                "select ts,sim,data from cells where ts>?", (now_s - 86400,)
            ):
                try:
                    lst = json.loads(data)
                except (TypeError, json.JSONDecodeError) as exc:
                    _LOG.debug("hist_bundle.cells_json", exc)
                    continue
                hb = int(ts // 3600) * 3600
                for r in lst:
                    seen_hours[hb].add((r.get("pci"), r.get("earfcn")))
            out["cellcounts"] = [[h, len(v)] for h, v in sorted(seen_hours.items())]
            out["events"] = [
                [str(r[0]), r[2], str(r[3])[:90]]
                for r in c.execute(
                    "select ts,src,kind,data from events where ts>? order by ts",
                    (now_s - 86400,),
                )
            ][-80:]
    except sqlite3.Error as exc:
        _LOG.warning("hist_bundle.query", exc)
    return out


def s2_bundle():
    b = {"ts": time.time()}
    for k, f in (
        ("state", f"{config.SENT}/deck_state.json"),
        ("watchdog", f"{config.SENT}/watchdog_state.json"),
    ):
        try:
            with open(f, "r", encoding="utf-8") as fh:
                b[k] = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            _LOG.debug("s2_bundle.json", exc, context=f)
            b[k] = None
    # honest LTE: if USB-diag artifacts fresh, diag stream is LIVE via i9/COM3
    try:
        fresh = [p for p in glob.glob(config.USB_RING + "/*") if time.time() - os.path.getmtime(p) < 900]
        if fresh and isinstance(b.get("state"), dict):
            b["state"]["lte"] = "DIAG_LIVE_VIA_USB"
            b["state"]["lte_diag_bytes"] = sum(os.path.getsize(p) for p in fresh)
    except OSError as exc:
        _LOG.debug("s2_bundle.usb_ring", exc)
    # HUD: merge decoded-cell cache so contacts persist across state churn
    try:
        with open(config.SENT + "/decoded_cells.json", "r", encoding="utf-8") as fh:
            dec = json.load(fh)
        if isinstance(dec, list):
            cur = b.get("state") or {}
            have = set((c.get("pci"), c.get("earfcn")) for c in (cur.get("lte_cells") or []))
            by_key = {}
            lst = cur.setdefault("lte_cells", [])
            for c in lst:
                by_key[(c.get("pci"), c.get("earfcn"))] = c
            for c in dec:
                k = (c.get("pci"), c.get("earfcn"))
                if k not in have:
                    lst.append(c)
                else:
                    tgt = by_key[k]
                    for fld in (
                        "mib",
                        "mib_t",
                        "paging_win",
                        "paging_recs",
                        "tac",
                        "cell_id",
                        "mcc",
                        "mnc",
                    ):
                        if fld in c and c[fld] is not None:
                            tgt[fld] = c[fld]
            b["state"] = cur
    except (OSError, json.JSONDecodeError) as exc:
        _LOG.debug("s2_bundle.decoded_cells", exc)
    try:
        with open("/data/adb/edge-core/phy_rssi.json", "r", encoding="utf-8") as fh:
            b["phy"] = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        b["phy"] = None
        b["phy_err"] = repr(e)
    try:
        with open("/data/adb/edge-core/mib_obs.json", "r", encoding="utf-8") as fh:
            b["mib"] = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        _LOG.debug("s2_bundle.mib_obs", exc)
        b["mib"] = None
    try:
        with open("/data/adb/edge-core/paging_obs.json", "r", encoding="utf-8") as fh:
            b["paging"] = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        _LOG.debug("s2_bundle.paging_obs", exc)
        b["paging"] = None
    try:
        b["ha_ts"] = os.path.getmtime("/data/adb/edge-core/ha_ok")
    except OSError as exc:
        _LOG.debug("s2_bundle.ha_ok", exc)
        b["ha_ts"] = None
    try:  # SIB1 identity per PCI (ECI/TAC/PLMN) if decoded
        with closing(config.s2_db()) as c1:
            sibs = {}
            for pci, data in c1.execute(
                "SELECT pci, data FROM (SELECT pci,data FROM sib1 ORDER BY ts DESC LIMIT 40)"
            ):
                j = json.loads(data)
                if pci not in sibs and (j.get("cell_id") is not None or j.get("tac") is not None):
                    sibs[pci] = j
            for cc in (b.get("state") or {}).get("lte_cells") or []:
                j = sibs.get(cc.get("pci"))
                if j:
                    cc.update({k: v for k, v in j.items() if v is not None})
    except (sqlite3.Error, json.JSONDecodeError) as exc:
        _LOG.debug("s2_bundle.sib1", exc)
    b["wifi"] = wifi_rows()
    b["ring"] = ring_files()
    try:
        with closing(config.s2_db()) as c:
            b["cells_n"] = c.execute("select count(*) from cells").fetchone()[0]
            b["gnss_n"] = c.execute("select count(*) from gnss").fetchone()[0]
    except sqlite3.Error as exc:
        _LOG.debug("s2_bundle.counts", exc)
        b["cells_n"] = 0
        b["gnss_n"] = 0
    return b


def earfcn_mhz(e):
    if 2000 <= e <= 3419:
        return 2620.0 + 0.1 * (e - 2000)
    if 1650 <= e <= 1734:
        return 1805.0 + 0.1 * (e - 1650)
    if 9660 <= e <= 9939:
        return 1930.0 + 0.1 * (e - 9660)
    return None


def mib_fp(mib):
    if not mib:
        return ""
    return ",".join(str(mib.get(k, "")) for k in ("dl_bw", "phich", "sched_br", "part_earfcn"))


def insights_bundle():
    now = time.time()
    t24 = now - 86400
    with closing(config.s2_db()) as c:
        per = {}
        for key, ts, v in c.execute("SELECT key,ts,v FROM rssi_hist WHERE ts>=?", (t24,)):
            d = per.setdefault(key, [])
            d.append((ts, v))
        names = {}
        try:
            for b, nm, m in c.execute("SELECT bssid,ssid,mhz FROM wifi"):
                names["w:" + b] = nm or "<hidden>"
        except sqlite3.Error as exc:
            _LOG.debug("insights_bundle.wifi", exc)
        out = {"now": now, "contacts": {}}
        for key, pts in per.items():
            n = len(pts)
            if n < 5:
                continue
            pts.sort()
            last = pts[-1][0]
            sx = sy = sxx = sxy = 0.0
            m60 = 0
            for ts, v in pts:
                if ts >= now - 3600:
                    x = (ts - now) / 3600.0
                    sx += x
                    sy += v
                    sxx += x * x
                    sxy += x * v
                    m60 += 1
            slope = 0.0
            if m60 >= 5 and (m60 * sxx - sx * sx) != 0:
                slope = (m60 * sxy - sx * sy) / (m60 * sxx - sx * sx)
            ci = max(range(n), key=lambda i: pts[i][1])
            out["contacts"][key] = {
                "n": n,
                "last_ago": int(now - last),
                "slope": round(slope, 2),
                "dwell_h": len(set(int(t // 3600) for t, _ in pts)),
                "close": pts[ci][1],
                "close_ago": int(now - pts[ci][0]),
                "label": names.get(key, key[:16]),
            }
        arr = []
        for key, mn in c.execute("SELECT key,MIN(ts) FROM rssi_hist GROUP BY key"):
            if mn and now - mn < 900 and key in out["contacts"]:
                arr.append(key)
        out["arrivals"] = arr[:50]
        out["approaching"] = sorted(
            [k for k, d in out["contacts"].items() if d["slope"] >= 0.4],
            key=lambda k: -out["contacts"][k]["slope"],
        )[:50]
        out["receding"] = sorted(
            [k for k, d in out["contacts"].items() if d["slope"] <= -0.4],
            key=lambda k: out["contacts"][k]["slope"],
        )[:50]
        return out


def field_bundle():
    now = time.time()
    mins = 1440
    t0 = now - mins * 60
    with closing(config.s2_db()) as c:
        mhz_map = {}
        labels = {}
        for b, mhz, ssid in c.execute("select bssid,mhz,ssid from wifi"):
            if mhz:
                mhz_map["w:" + b] = float(mhz)
                labels["w:" + b] = ssid or b
        rows = {}
        for k, ts, v in c.execute("select key,ts,v from rssi_hist where ts>=?", (t0,)):
            mi = int((ts - t0) // 60)
            if 0 <= mi < mins:
                d = rows.setdefault(k, {})
                cur = d.get(mi)
                if cur is None or v > cur:
                    d[mi] = v
        evts = []
        prev_fp = {}
        for ts, data in c.execute("select ts,data from cells where ts>=? order by ts", (t0,)):
            try:
                arr = json.loads(data)
            except (TypeError, json.JSONDecodeError) as exc:
                _LOG.debug("field_bundle.cells_json", exc)
                continue
            for cell in arr:
                pci = cell.get("pci")
                e = cell.get("earfcn")
                if pci is None or e is None:
                    continue
                mhz = earfcn_mhz(e)
                if mhz is None:
                    continue
                k = "L:%s:%s" % (pci, e)
                mhz_map[k] = mhz
                labels.setdefault(k, "PCI " + str(pci))
                mi = int((ts - t0) // 60)
                if 0 <= mi < mins:
                    rows.setdefault(k, {})[mi] = -45
                fp = mib_fp(cell.get("mib"))
                if fp:
                    if k in prev_fp and prev_fp[k] != fp:
                        evts.append({"t": ts, "mhz": mhz, "rule": "CELL_RECONFIG"})
                    prev_fp[k] = fp
        for ts, kind, data in c.execute(
            "select ts,kind,data from events where ts>=? and kind in "
            "('NEW_BSSID','NEW_CELL','CELL_RECONFIG','WATCHLIST_SEEN') order by ts",
            (t0,),
        ):
            mhz = None
            if data:
                m = re.search(r"([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", data)
                if m:
                    mhz = mhz_map.get("w:" + m.group(0).lower())
                if mhz is None:
                    m2 = re.search(r"(?:earfcn|EARFCN)[^0-9]{0,3}([0-9]{1,5})", str(data))
                    if m2:
                        mhz = earfcn_mhz(int(m2.group(1)))
            if mhz is None:
                continue
            evts.append({"t": ts, "mhz": mhz, "rule": kind})
        watch = [r[0] for r in c.execute("select key from watch")]
    keys_out = []
    for k, d in rows.items():
        if len(d) < 3 or k not in mhz_map:
            continue
        row = "".join(chr(max(33, min(122, int(d[m]) + 140))) if m in d else "." for m in range(mins))
        keys_out.append(
            {
                "k": k,
                "mhz": mhz_map[k],
                "label": labels.get(k, k),
                "kind": "lte" if k.startswith("L:") else "wifi",
                "row": row,
            }
        )
    evts.sort(key=lambda x: x["t"])
    dedup = []
    seen_sig = {}
    for e in evts:
        sig = (e["rule"], round(e["mhz"]))
        if sig in seen_sig and e["t"] - seen_sig[sig] < 180:
            continue
        seen_sig[sig] = e["t"]
        dedup.append(e)
    evts = dedup[-400:]
    return {
        "t0": t0,
        "t1": now,
        "mins": mins,
        "keys": keys_out,
        "evts": [{"t": e["t"], "mhz": e["mhz"], "rule": e["rule"]} for e in evts],
        "watch": watch,
    }


def contact_data(key):
    with closing(config.s2_db()) as c:
        out = {"key": key, "hist": [], "facts": None, "note": "", "watch": False}
        if key.startswith("w:"):
            r = c.execute(
                "SELECT bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last FROM wifi WHERE bssid=?",
                (key[2:],),
            ).fetchone()
            if r:
                out["facts"] = dict(
                    zip(("bssid", "ssid", "chan", "mhz", "rssi", "cipher", "vendor", "first", "last"), r)
                )
        for ts, v in c.execute("SELECT ts,v FROM rssi_hist WHERE key=? ORDER BY ts DESC LIMIT 720", (key,)):
            out["hist"].append([round(ts), v])
        n = c.execute("SELECT txt FROM notes WHERE key=?", (key,)).fetchone()
        if n:
            out["note"] = n[0]
        if c.execute("SELECT ts FROM watch WHERE key=?", (key,)).fetchone():
            out["watch"] = True
        days = set()
        for ts, v in c.execute(
            "SELECT ts,v FROM rssi_hist WHERE key=? AND ts>?",
            (key, time.time() - 7 * 86400),
        ):
            days.add(time.strftime("%Y%m%d", time.localtime(ts)))
        out["active_days_7d"] = len(days)
        return out


def hists_data(mins=40):
    with closing(config.s2_db()) as c:
        t0 = time.time() - mins * 60
        keys = [
            r[0]
            for r in c.execute(
                "SELECT key FROM (SELECT key,MAX(ts) m FROM rssi_hist GROUP BY key ORDER BY m DESC LIMIT 60)"
            )
        ]
        out = {}
        for k in keys:
            out[k] = [
                [round(ts), v]
                for ts, v in c.execute(
                    "SELECT ts,v FROM rssi_hist WHERE key=? AND ts>=? ORDER BY ts", (k, t0)
                )
            ]
        return out


def meta_data():
    with closing(config.s2_db()) as c:
        watch = [r[0] for r in c.execute("SELECT key FROM watch")]
        occ = {}
        for b, nn in c.execute(
            'SELECT CASE WHEN mhz>4900 THEN "5G" WHEN mhz>2480 THEN "SUB5" ELSE "2.4G" END,COUNT(*) FROM wifi GROUP BY 1'
        ):
            occ[b] = nn
        pres = c.execute(
            "SELECT COUNT(DISTINCT key) FROM rssi_hist WHERE ts>?", (time.time() - 3600,)
        ).fetchone()[0]
        hist_n = c.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0]
        return {"watch": watch, "occ": occ, "presence_1h": pres, "hist_rows": hist_n}
