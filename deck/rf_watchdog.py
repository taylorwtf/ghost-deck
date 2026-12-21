#!/usr/bin/env python3
# rf_watchdog.py - STAGE2 alert engine. Reads live feeds; never invents.
# Wi-Fi rules (LIVE now): NEW_BSSID, EVIL_TWIN (same SSID, diff BSSID, same/adjacent chan),
# OPEN_CIPHER on named SSID. LTE rules (armed; active when sim=READY): UNSEEN_PCI_TAC,
# RAT_DOWNGRADE, RSRP_DROP>15dB. BLE tracker rule dormant (STANDBY_STACK_LOCKED).
import json, os, queue, sqlite3, sys, threading, time, urllib.request

DB = "/root/deck/rf.db"
STATE = "/data/adb/edge-core/deck_state.json"
BASE = "/root/deck/watchdog.json"
OUT = "/data/adb/edge-core/watchdog_state.json"
WD_RESET = "/data/adb/edge-core/wd_reset"
LTE_STATE = "/data/adb/edge-core/lte_state.json"
MIB_OBS = "/data/adb/edge-core/mib_obs.json"
PAGING_OBS = "/data/adb/edge-core/paging_obs.json"
HA_URL = os.environ.get("HA_URL", "http://192.168.137.1:8123")  # operator-authoritative; old HA IPs are banned, do not reintroduce
HA_TOKEN_FILE = "/root/deck/ha_token"
HA_TIMEOUT = 2
HA_QUEUE_MAX = 64
HA_BACKOFF_BASE = 5.0
HA_BACKOFF_MAX = 60.0
CYCLE = 10
SQLITE_TIMEOUT = 15
SQLITE_BUSY_TIMEOUT_MS = 15000
LOOP_BACKOFF_BASE = 5.0
LOOP_BACKOFF_MAX = 60.0
EVIL_TWIN_RECENCY_S = 300
MIN_SYNCED_EPOCH_S = 1_577_836_800.0  # 2020-01-01T00:00:00Z; skip pruning when RTC is unsynced
BSSID_RETENTION_S = 30 * 86400  # aligned with rf_collector.py wifi retention
CELL_RETENTION_S = 7 * 86400    # aligned with rf_collector.py cells retention
PRUNE_INTERVAL_S = 3600
WATCH_STATE_FLUSH_S = 300       # well below 1800s WATCHLIST_SEEN offline gap
IGNORED_SSIDS = frozenset({"<hidden>", "<unknown ssid>"})
_hb = 0
_persisted_watch_last = {}
_last_prune_mono = None


def _is_named_ssid(ssid):
    if not ssid:
        return False
    norm = str(ssid).strip()
    if len(norm) >= 2 and norm[0] == '"' and norm[-1] == '"':
        norm = norm[1:-1].strip()
    return bool(norm) and norm.lower() not in IGNORED_SSIDS
_ha_lock = threading.Lock()
_ha_queue = None
_ha_worker = None
_ha_consec_fails = 0
_ha_cooldown_until = 0.0
_HA_STOP = object()

ALERT_T = {}


def _prune_alert_t(target, now_mono):
    expired = [k for k, exp in target.items() if exp <= now_mono]
    for k in expired:
        del target[k]
    return bool(expired)


def fresh(rule, key, cool=900, alert_t=None):
    import hashlib
    target = ALERT_T if alert_t is None else alert_t
    t = time.monotonic()
    _prune_alert_t(target, t)
    k = rule + "|" + hashlib.sha1(str(key).encode()).hexdigest()[:12]
    prev = target.get(k)
    if prev is not None and t < prev:
        return False
    target[k] = t + cool
    return True


def _same_file_stat(st1, st2):
    return (
        st1.st_dev == st2.st_dev
        and st1.st_ino == st2.st_ino
        and st1.st_mtime_ns == st2.st_mtime_ns
        and st1.st_size == st2.st_size
    )

def now(): return time.strftime("%FT%T%z")

def _read_ha_token():
    try:
        with open(HA_TOKEN_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _ha_deliver(entity, state, attrs):
    global _ha_consec_fails, _ha_cooldown_until
    now_mono = time.monotonic()
    if now_mono < _ha_cooldown_until:
        return
    base_url = (HA_URL or "").strip().rstrip("/")
    if not base_url:
        return
    tok = _read_ha_token()
    if not tok:
        return
    try:
        req = urllib.request.Request(
            f"{base_url}/api/states/{entity}",
            data=json.dumps({"state": str(state), "attributes": attrs}).encode(),
            headers={"Authorization": "Bearer " + tok,
                     "Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=HA_TIMEOUT) as resp:
            resp.read()
        _ha_consec_fails = 0
        _ha_cooldown_until = 0.0
    except Exception:
        _ha_consec_fails += 1
        delay = min(HA_BACKOFF_MAX, HA_BACKOFF_BASE * (2 ** (_ha_consec_fails - 1)))
        _ha_cooldown_until = time.monotonic() + delay


def _ha_worker_loop(q):
    while True:
        item = q.get()
        try:
            if item is _HA_STOP:
                return
            entity, state, attrs = item
            _ha_deliver(entity, state, attrs)
        finally:
            q.task_done()


def _ensure_ha_worker():
    global _ha_queue, _ha_worker
    with _ha_lock:
        if _ha_queue is None:
            _ha_queue = queue.Queue(maxsize=HA_QUEUE_MAX)
        if _ha_worker is None or not _ha_worker.is_alive():
            q = _ha_queue
            _ha_worker = threading.Thread(
                target=_ha_worker_loop,
                args=(q,),
                name="rf-watchdog-ha-push",
                daemon=True,
            )
            _ha_worker.start()
        return _ha_queue


def stop_ha_worker(timeout=5.0, drain=True):
    """Stop the background HA push worker and reset queue/backoff state."""
    global _ha_queue, _ha_worker, _ha_consec_fails, _ha_cooldown_until
    with _ha_lock:
        q = _ha_queue
        t = _ha_worker
        _ha_queue = None
        _ha_worker = None
    if q is not None:
        if not drain:
            while True:
                try:
                    q.get_nowait()
                    q.task_done()
                except queue.Empty:
                    break
            try:
                q.put_nowait(_HA_STOP)
            except queue.Full:
                pass
        else:
            try:
                q.put(_HA_STOP, timeout=timeout)
            except queue.Full:
                pass
    if t is not None and t.is_alive():
        t.join(timeout=timeout)
    with _ha_lock:
        _ha_consec_fails = 0
        _ha_cooldown_until = 0.0


def ha_push(entity, state, attrs):
    # Home Assistant REST push; non-blocking best-effort sink for phone-side alerting
    base_url = (HA_URL or "").strip().rstrip("/")
    if not base_url:
        return False
    payload_attrs = dict(attrs) if isinstance(attrs, dict) else attrs
    q = _ensure_ha_worker()
    try:
        q.put_nowait((entity, state, payload_attrs))
        return True
    except queue.Full:
        return False


def normalize_base(base):
    """Normalize baseline structure and migrate legacy list-formatted ssid_bss entries."""
    dirty = False
    if not isinstance(base, dict):
        return {"bssids": {}, "ssid_bss": {}}, True
    if not isinstance(base.get("bssids"), dict):
        base["bssids"] = {}
        dirty = True
    ssid_bss = base.get("ssid_bss")
    if not isinstance(ssid_bss, dict):
        base["ssid_bss"] = {}
        dirty = True
    else:
        for ssid, entries in list(ssid_bss.items()):
            if isinstance(entries, dict):
                continue
            migrated = {}
            if isinstance(entries, list):
                for item in entries:
                    if (
                        isinstance(item, (list, tuple))
                        and len(item) == 2
                        and isinstance(item[0], str)
                        and item[0]
                        and isinstance(item[1], (int, float))
                        and not isinstance(item[1], bool)
                    ):
                        migrated[item[0]] = item[1]
            ssid_bss[ssid] = migrated
            dirty = True
    return base, dirty


def _sync_persisted_watch_last(base):
    _persisted_watch_last.clear()
    wl = base.get("watch_state") if isinstance(base, dict) else None
    if isinstance(wl, dict):
        for k, v in wl.items():
            if isinstance(v, dict):
                last_val = v.get("last")
                if isinstance(last_val, (int, float)) and not isinstance(last_val, bool):
                    _persisted_watch_last[k] = last_val


def load_base(path=None):
    target = BASE if path is None else path
    base = {"bssids": {}, "ssid_bss": {}}
    loaded = False
    try:
        with open(target) as f:
            base = json.load(f)
        loaded = True
    except Exception:
        pass
    base, dirty = normalize_base(base)
    _sync_persisted_watch_last(base)
    return base, (dirty if loaded else False)


def load_alerts(path=None):
    """Hydrate prior valid alert dicts from watchdog_state.json and mark them pushed."""
    target = OUT if path is None else path
    try:
        with open(target) as f:
            data = json.load(f)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    raw_alerts = data.get("alerts")
    if not isinstance(raw_alerts, list):
        return []
    hydrated = []
    pushed_ts = time.time()
    for item in raw_alerts:
        if not isinstance(item, dict):
            continue
        rule = item.get("rule")
        if not isinstance(rule, str) or not rule.strip():
            continue
        entry = dict(item)
        if "_pushed" not in entry:
            entry["_pushed"] = pushed_ts
        hydrated.append(entry)
    return hydrated[-200:]


def _open_db(path=None):
    target = DB if path is None else path
    conn = sqlite3.connect(target, timeout=SQLITE_TIMEOUT)
    try:
        conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
    except Exception:
        conn.close()
        raise
    return conn


class _BaseStage:
    """Lightweight per-section copy-on-write staging for baseline state."""

    def __init__(self, orig):
        self._orig = orig
        self._top = None
        self._copied_sections = set()
        self._copied_ssid_maps = set()

    def _cur(self):
        return self._top if self._top is not None else self._orig

    def _ensure_top(self):
        if self._top is None:
            self._top = dict(self._orig)
        return self._top

    def get(self, key, default=None):
        return self._cur().get(key, default)

    def has_key(self, key):
        return key in self._cur()

    def get_section(self, name):
        val = self._cur().get(name)
        return val if isinstance(val, dict) else {}

    def set_key(self, key, value):
        self._ensure_top()[key] = value

    def mut_section(self, name):
        top = self._ensure_top()
        if name not in self._copied_sections:
            existing = top.get(name)
            top[name] = dict(existing) if isinstance(existing, dict) else {}
            self._copied_sections.add(name)
        return top[name]

    def mut_ssid_map(self, ssid):
        ssid_bss = self.mut_section("ssid_bss")
        if ssid not in self._copied_ssid_maps:
            existing = ssid_bss.get(ssid)
            ssid_bss[ssid] = dict(existing) if isinstance(existing, dict) else {}
            self._copied_ssid_maps.add(ssid)
        return ssid_bss[ssid]

    def finalize(self):
        return self._top if self._top is not None else self._orig


def _prune_baseline(stage, wifi_last, active_cell_keys, ts):
    """Evict stale baseline entries aligned with rf_collector retention windows."""
    pruned = False

    bssids_ro = stage.get_section("bssids")
    evicted_bssids = set()
    for bssid, info in bssids_ro.items():
        if bssid in wifi_last:
            continue
        first_ts = info.get("first") if isinstance(info, dict) else None
        if (
            isinstance(first_ts, (int, float))
            and not isinstance(first_ts, bool)
            and (ts - first_ts) >= BSSID_RETENTION_S
        ):
            evicted_bssids.add(bssid)
    if evicted_bssids:
        bssids_mut = stage.mut_section("bssids")
        for bssid in evicted_bssids:
            del bssids_mut[bssid]
        pruned = True

    ssid_bss_ro = stage.get_section("ssid_bss")
    empty_ssids = []
    for ssid, bmap in ssid_bss_ro.items():
        if not isinstance(bmap, dict):
            continue
        if evicted_bssids:
            to_drop = [b for b in evicted_bssids if b in bmap]
            if to_drop:
                if len(to_drop) == len(bmap):
                    empty_ssids.append(ssid)
                else:
                    smap_mut = stage.mut_ssid_map(ssid)
                    for b in to_drop:
                        del smap_mut[b]
                    pruned = True
                continue
        if not bmap:
            empty_ssids.append(ssid)
    if empty_ssids:
        ssid_bss_mut = stage.mut_section("ssid_bss")
        for ssid in empty_ssids:
            del ssid_bss_mut[ssid]
        pruned = True

    cur_day = int(ts // 86400)
    ce_ro = stage.get_section("cipher_evt")
    stale_ce = [
        k for k, day_val in ce_ro.items()
        if not isinstance(day_val, (int, float))
        or isinstance(day_val, bool)
        or day_val < cur_day
    ]
    if stale_ce:
        ce_mut = stage.mut_section("cipher_evt")
        for k in stale_ce:
            del ce_mut[k]
        pruned = True

    cells_ro = stage.get_section("cells")
    stale_cells = [
        k for k, cell_ts in cells_ro.items()
        if k not in active_cell_keys
        and isinstance(cell_ts, (int, float))
        and not isinstance(cell_ts, bool)
        and (ts - cell_ts) >= CELL_RETENTION_S
    ]
    if stale_cells:
        cells_mut = stage.mut_section("cells")
        for k in stale_cells:
            del cells_mut[k]
        pruned = True

    return pruned


def run_cycle(base, alerts, dirty=False):
    global _hb, _last_prune_mono
    reset_stat = None
    try:
        reset_stat = os.stat(WD_RESET)
    except FileNotFoundError:
        reset_stat = None
    if reset_stat is not None:
        stage = _BaseStage({"bssids": {}, "ssid_bss": {}})
        base_alerts = []
        new_alerts = [{"ts": now(), "sev": "INFO", "rule": "BASELINE", "data": "cleared by operator"}]
        next_dirty = True
    else:
        stage = _BaseStage(base)
        base_alerts = alerts
        new_alerts = []
        next_dirty = bool(dirty)
    now_mono = time.monotonic()
    next_alert_t = {k: exp for k, exp in ALERT_T.items() if exp > now_mono}
    seeded_watch_last = {}
    ran_prune = False
    try:
        with open(STATE) as f:
            st = json.load(f)
    except Exception:
        st = {}
    try:
        with open(LTE_STATE) as f:
            st["cells"] = json.load(f).get("cells") or []
    except Exception:
        st["cells"] = []
    db = _open_db()
    try:
        rows = db.execute("select bssid,ssid,mhz,rssi,cipher,last from wifi").fetchall()
        ts = time.time()
        wifi_last = {bssid: last for bssid, _, _, _, _, last in rows}
        # watchlist rule: watched contact reappearing after >=30m gap -> HIGH
        try:
            wk = set(r[0] for r in db.execute("SELECT key FROM watch") if r[0].startswith("w:"))
            wl_ro = stage.get_section("watch_state")
            for k in wk:
                last_seen = wifi_last.get(k[2:])
                if last_seen is None:
                    continue
                prev_entry = wl_ro.get(k)
                prev = prev_entry.get("last", 0) if isinstance(prev_entry, dict) else 0
                if prev and (last_seen - prev) > 1800 and (ts - last_seen) < 300:
                    _d = {"ts": now(), "sev": "HIGH", "rule": "WATCHLIST_SEEN",
                          "key": "WATCH:" + k,
                          "data": k + " back after %dm offline" % int((last_seen - prev) / 60)}
                    if fresh("WATCHLIST_SEEN", k, alert_t=next_alert_t):
                        new_alerts.append(_d)
                        db.execute("INSERT INTO events VALUES(?,?,?,?)",
                                   (ts, "watch", "WATCHLIST_SEEN", k))
                        next_dirty = True
                new_entry = {"last": last_seen}
                if prev_entry != new_entry:
                    stage.mut_section("watch_state")[k] = new_entry
                    if k not in wl_ro:
                        next_dirty = True
                    else:
                        persisted_last = _persisted_watch_last.get(k)
                        if persisted_last is None:
                            ref_last = prev
                            if isinstance(prev, (int, float)) and not isinstance(prev, bool):
                                seeded_watch_last[k] = prev
                        elif prev:
                            ref_last = min(persisted_last, prev)
                        else:
                            ref_last = persisted_last
                        if (last_seen - ref_last) >= WATCH_STATE_FLUSH_S:
                            next_dirty = True
            stale_wk = [k for k in wl_ro if k not in wk]
            if stale_wk:
                wl_mut = stage.mut_section("watch_state")
                for k in stale_wk:
                    del wl_mut[k]
                next_dirty = True
        except sqlite3.OperationalError:
            raise
        except Exception:
            pass

        n_nb = sum(1 for a in base_alerts if a.get("rule") == "NEW_BSSID") + sum(
            1 for a in new_alerts if a.get("rule") == "NEW_BSSID"
        )
        for bssid, ssid, mhz, rssi, cipher, last in rows:
            if bssid not in stage.get_section("bssids"):
                stage.mut_section("bssids")[bssid] = {"ssid": ssid, "first": last}
                next_dirty = True
                # flood control: cap NEW_BSSID alerts, DB event always logged
                if n_nb < 10:
                    new_alerts.append({"ts": now(), "sev": "INFO", "rule": "NEW_BSSID",
                                       "data": f"{ssid} {bssid} ch{mhz}"})
                    n_nb += 1
                db.execute("insert into events values(?,?,?,?)",
                           (ts, "wifi", "NEW_BSSID", bssid))
            if _is_named_ssid(ssid):
                ssid_map = stage.get_section("ssid_bss").get(ssid)
                if not isinstance(ssid_map, dict):
                    ssid_map = stage.mut_ssid_map(ssid)
                    next_dirty = True
                if last is not None and (ts - last) < EVIL_TWIN_RECENCY_S:
                    for b2, m2 in ssid_map.items():
                        if b2 == bssid or m2 is None or mhz is None or abs(m2 - mhz) > 25:
                            continue
                        b2_last = wifi_last.get(b2)
                        if b2_last is None or (ts - b2_last) >= EVIL_TWIN_RECENCY_S:
                            continue
                        b_lo, b_hi = (bssid, b2) if bssid < b2 else (b2, bssid)
                        key = f"EVIL_TWIN:{ssid}:{b_lo}:{b_hi}"
                        if not any(a.get("key") == key for a in base_alerts) and not any(
                            a.get("key") == key for a in new_alerts
                        ):
                            _d = {"ts": now(), "sev": "HIGH", "rule": "EVIL_TWIN",
                                  "key": key, "data": f"{ssid}: {bssid}@{mhz} vs {b2}@{m2}"}
                            if fresh("EVIL_TWIN", key, alert_t=next_alert_t):
                                new_alerts.append(_d)
                                db.execute("INSERT INTO events VALUES(?,?,?,?)",
                                           (ts, "watchdog", "EVIL_TWIN", _d["data"]))
                if ssid_map.get(bssid) != mhz:
                    stage.mut_ssid_map(ssid)[bssid] = mhz
                    next_dirty = True
            if cipher in ("OPEN", "WPA-PSK", "?") and _is_named_ssid(ssid):
                _day = int(ts // 86400)
                _ce = stage.get_section("cipher_evt")
                if _ce.get(bssid + "|" + cipher) != _day:
                    stage.mut_section("cipher_evt")[bssid + "|" + cipher] = _day
                    next_dirty = True
                    db.execute("insert into events values(?,?,?,?)",
                               (ts, "watchdog", "CIPHER_" + cipher, f"{ssid} {bssid}"))
        cells = st.get("cells") or []
        active_cell_keys = set()
        if cells:
            for c in cells:
                pci = c.get("pci")
                if pci is None:
                    continue
                tac = c.get("tac")
                key_id = "%s:%s" % (pci, tac if tac is not None else "?")
                active_cell_keys.add(key_id)
                if key_id not in stage.get_section("cells"):
                    stage.mut_section("cells")[key_id] = c.get("t", ts)
                    next_dirty = True
                    new_alerts.append({"ts": now(), "sev": "INFO", "rule": "NEW_CELL",
                                       "key": "CELL:" + key_id,
                                       "data": "PCI %s TAC %s EARFCN %s" % (
                                           pci, tac or "unknown", c.get("earfcn"))})
                    db.execute("insert into events values(?,?,?,?)",
                               (ts, "watchdog", "NEW_CELL", key_id))
        if (
            reset_stat is None
            and rows
            and ts >= MIN_SYNCED_EPOCH_S
            and (_last_prune_mono is None or (now_mono - _last_prune_mono) >= PRUNE_INTERVAL_S)
        ):
            ran_prune = True
            if _prune_baseline(stage, wifi_last, active_cell_keys, ts):
                next_dirty = True
        # --- MIB fingerprint: CELL_RECONFIG / FAKE_STATION (LTE identity layer)
        mob = None
        try:
            with open(MIB_OBS) as f:
                mob = json.load(f)
        except (OSError, ValueError):
            pass
        fp = mob.get("last") if isinstance(mob, dict) else None
        if isinstance(fp, dict) and fp:
            prev = stage.get("mib")
            if prev is None:
                stage.set_key("mib", fp)
                next_dirty = True
                new_alerts.append({"ts": now(), "sev": "INFO", "rule": "MIB_BASELINE",
                                   "key": "MIB",
                                   "data": "dl_bw %s phich %s partEARFCN %s" % (
                                       fp.get("dl_bw"), fp.get("phich"),
                                       fp.get("part_earfcn"))})
            elif prev != fp:
                prev_d = prev if isinstance(prev, dict) else {}
                _d = {"ts": now(), "sev": "HIGH", "rule": "CELL_RECONFIG",
                      "key": "MIB",
                      "data": "MIB fingerprint changed: dl_bw %s->%s phich %s->%s partEARFCN %s->%s" % (
                          prev_d.get("dl_bw"), fp.get("dl_bw"),
                          prev_d.get("phich"), fp.get("phich"),
                          prev_d.get("part_earfcn"), fp.get("part_earfcn"))}
                if fresh("CELL_RECONFIG", _d.get("data", ""), alert_t=next_alert_t):
                    new_alerts.append(_d)
                db.execute("insert into events values(?,?,?,?)",
                           (ts, "watchdog", "CELL_RECONFIG", json.dumps(fp)))
                stage.set_key("mib", fp)
                next_dirty = True
        # --- paging volume: attach/paging traffic evidence per window
        try:
            with open(PAGING_OBS) as f:
                pob = json.load(f)
            cur_paging = stage.get("paging_recs", 0)
            if pob.get("recs", 0) > 0 and cur_paging and pob["recs"] > 5 * cur_paging:
                new_alerts.append({"ts": now(), "sev": "INFO", "rule": "PAGING_SPIKE",
                                   "key": "PAGING",
                                   "data": "paging records %s vs baseline %s" % (
                                       pob["recs"], cur_paging)})
            new_paging_recs = pob.get("recs", cur_paging)
            if not stage.has_key("paging_recs") or stage.get("paging_recs") != new_paging_recs:
                stage.set_key("paging_recs", new_paging_recs)
                next_dirty = True
        except Exception:
            pass
        db.commit()
    finally:
        db.close()
    next_base = stage.finalize()
    # collect unpushed alerts and heartbeat, persist OUT and BASE first, then dispatch HA pushes
    pending_pushes = []
    staged_base_alerts = None
    for idx, a in enumerate(base_alerts):
        if "_pushed" not in a:
            if staged_base_alerts is None:
                staged_base_alerts = list(base_alerts)
            stamped = dict(a)
            stamped["_pushed"] = ts
            staged_base_alerts[idx] = stamped
            pending_pushes.append((
                "sensor.rfdeck_alert",
                stamped.get("rule"),
                {"sev": stamped.get("sev"), "data": stamped.get("data"),
                 "key": stamped.get("key", ""), "ts": stamped.get("ts")},
            ))
    for a in new_alerts:
        if "_pushed" not in a:
            a["_pushed"] = ts
            pending_pushes.append((
                "sensor.rfdeck_alert",
                a.get("rule"),
                {"sev": a.get("sev"), "data": a.get("data"),
                 "key": a.get("key", ""), "ts": a.get("ts")},
            ))
    next_hb = _hb + 1
    if next_hb % 6 == 1:
        pending_pushes.append(("sensor.rfdeck_link", "LIVE", {"deck": "tb-x704v", "cycle": ts}))
    if staged_base_alerts is None and not new_alerts and len(base_alerts) <= 200:
        next_alerts = base_alerts
    else:
        src_base = base_alerts if staged_base_alerts is None else staged_base_alerts
        next_alerts = (src_base + new_alerts)[-200:]
    tmp = OUT + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"ts": now(), "watch": "LIVE", "rules_active":
                   ["NEW_BSSID", "EVIL_TWIN", "OPEN_CIPHER",
                    "LTE:CELLWATCH_ACTIVE" if cells else "LTE:ARMED_NO_SIM"],
                   "alerts": next_alerts[-50:], "baseline_bssids": len(next_base.get("bssids", {}))}, f)
    os.replace(tmp, OUT)
    if next_dirty:
        tmp = BASE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(next_base, f)
        os.replace(tmp, BASE)
        _sync_persisted_watch_last(next_base)
    elif seeded_watch_last:
        for k, v in seeded_watch_last.items():
            _persisted_watch_last.setdefault(k, v)
    if reset_stat is not None:
        try:
            cur_stat = os.stat(WD_RESET)
            if _same_file_stat(reset_stat, cur_stat):
                os.unlink(WD_RESET)
        except FileNotFoundError:
            pass
    if ran_prune:
        _last_prune_mono = now_mono
    ALERT_T.clear()
    ALERT_T.update(next_alert_t)
    _hb = next_hb
    for entity, state, attrs in pending_pushes:
        ha_push(entity, state, attrs)
    return next_base, next_alerts, next_dirty


def main():
    base, dirty = load_base()
    alerts = load_alerts()
    consec_errs = 0
    while True:
        try:
            base, alerts, _ = run_cycle(base, alerts, dirty=dirty)
            dirty = False
            consec_errs = 0
            delay = CYCLE
        except Exception as exc:
            consec_errs += 1
            delay = min(LOOP_BACKOFF_MAX, LOOP_BACKOFF_BASE * (2 ** (consec_errs - 1)))
            print(
                f"{now()} rf_watchdog cycle error ({type(exc).__name__}): {exc}; retrying in {delay:.1f}s",
                file=sys.stderr,
                flush=True,
            )
        time.sleep(delay)

if __name__ == "__main__":
    main()
