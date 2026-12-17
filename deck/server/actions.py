"""Control actions, operator asset management, acks, and kiosk hot-reload watcher."""

import base64
from contextlib import closing
import csv
import glob
import hashlib
import json
import os
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request

from . import auth, config
from .logging_util import RateLimitedLogger
from .telemetry import acks_get

_LOG = RateLimitedLogger("deck.actions", interval=60.0)


def do_action(p, auth_token=None):
    if not auth.verify_auth_token(auth_token):
        return {"ok": False, "err": "unauthorized"}
    if p.get("action") == "watch_add" and p.get("key"):
        with closing(config.wr_db()) as c:
            c.execute("INSERT OR REPLACE INTO watch VALUES(?,?)", (p["key"], time.time()))
            c.commit()
        config.evt("CTRL", "watch " + p["key"])
        return {"ok": True}
    if p.get("action") == "watch_del" and p.get("key"):
        with closing(config.wr_db()) as c:
            c.execute("DELETE FROM watch WHERE key=?", (p["key"],))
            c.commit()
        config.evt("CTRL", "unwatch " + p["key"])
        return {"ok": True}
    if p.get("action") == "note_set" and p.get("key") is not None:
        with closing(config.wr_db()) as c:
            if p.get("txt"):
                c.execute("INSERT OR REPLACE INTO notes VALUES(?,?)", (p["key"], str(p["txt"])[:200]))
            else:
                c.execute("DELETE FROM notes WHERE key=?", (p["key"],))
            c.commit()
        return {"ok": True}
    a = p.get("action")
    if a == "governor":
        g = p.get("value")
        if g not in ("powersave", "interactive", "performance"):
            return {"ok": False}
        for cpath in glob.glob("/sys/devices/system/cpu/cpu*/cpufreq/scaling_governor"):
            with open(cpath, "w", encoding="utf-8") as fh:
                fh.write(g)
        config.evt("CTRL", f"governor -> {g}")
        return {"ok": True, "gov": g}
    if a == "brightness":
        v = int(p.get("value", 128))
        mx = int(config.rd("/sys/class/leds/lcd-backlight/max_brightness", 255))
        v = max(10, min(mx, v))
        with open("/sys/class/leds/lcd-backlight/brightness", "w", encoding="utf-8") as fh:
            fh.write(str(v))
        config.evt("CTRL", f"brightness -> {v}/{mx}")
        return {"ok": True, "v": v}
    if a == "guard_toggle":
        pidf = f"{config.SENT}/guard-daemon.pid"
        pid = config.rd(pidf)
        if p.get("value") == "off" and pid:
            subprocess.run(["kill", pid])
            with open(pidf, "w", encoding="utf-8") as fh:
                fh.write("")
            with open(f"{config.SENT}/guard.state", "w", encoding="utf-8") as f:
                f.write("off 0 now")
            config.evt("CTRL", "guard OFF")
            return {"ok": True}
        subprocess.run(["sh", "/data/adb/modules/tb-x704v-edge/guard.sh"], start_new_session=True)
        config.evt("CTRL", "guard ON")
        return {"ok": True}
    if a == "restart_chroot":
        # detached: deck_server must not pkill itself mid-handler
        subprocess.run(
            ["sh", "-c", "sleep 1; pkill -f deck_server; sh /data/adb/modules/tb-x704v-edge/chroot-up.sh"],
            start_new_session=True,
        )
        config.evt("CTRL", "chroot+sshd restart requested")
        return {"ok": True}
    if a == "reload_kiosk":
        subprocess.run(["/system/bin/am", "force-stop", "com.local.deckkiosk"])
        subprocess.run(
            ["sh", "-c", "sleep 2; /system/bin/am start -n com.local.deckkiosk/.MainActivity"],
            start_new_session=True,
        )
        config.evt("CTRL", "kiosk reloaded")
        return {"ok": True}
    if a == "baseline":
        try:
            with open(f"{config.SENT}/wd_reset", "w", encoding="utf-8") as f:
                f.write(str(time.time()))
            config.evt("WATCHDOG", "baseline reset requested")
            return {"ok": True}
        except OSError as e:
            _LOG.warning("do_action.baseline", e)
            return {"ok": False, "err": str(e)}
    if a == "decode":
        try:
            out = subprocess.run(
                ["/usr/bin/python3", "-u", "/root/deck/lte_decode.py", "--once"],
                capture_output=True,
                text=True,
                timeout=300,
            )
            config.evt("LTE", "dlf decode: " + (out.stdout or out.stderr).strip()[:200])
            return {"ok": out.returncode == 0, "out": out.stdout[:500], "err": out.stderr[:300]}
        except (OSError, subprocess.SubprocessError) as e:
            _LOG.warning("do_action.decode", e)
            return {"ok": False, "err": str(e)}
    if a == "export":
        try:
            d = "/data/adb/edge-core/export/" + time.strftime("%Y%m%d_%H%M")
            os.makedirs(d)
            man = {}
            with closing(config.s2_db()) as c:
                for t in ("cells", "phy", "mib", "paging", "events", "wifi", "gnss"):
                    try:
                        cols = [r[1] for r in c.execute("PRAGMA table_info(%s)" % t)]
                        rows = c.execute("select * from %s" % t).fetchall()
                        fp = os.path.join(d, t + ".csv")
                        with open(fp, "w", encoding="utf-8", newline="") as fh:
                            w = csv.writer(fh)
                            w.writerow(cols)
                            w.writerows(rows)
                        with open(fp, "rb") as rfh:
                            digest = hashlib.sha256(rfh.read()).hexdigest()[:32]
                        man[t] = [len(rows), digest]
                    except (sqlite3.Error, OSError) as exc:
                        _LOG.warning("do_action.export_table", exc, context=t)
            with open(os.path.join(d, "manifest.json"), "w", encoding="utf-8") as mfh:
                json.dump(man, mfh)
            return {"ok": True, "dir": d, "tables": len(man)}
        except (OSError, sqlite3.Error) as e:
            _LOG.warning("do_action.export", e)
            return {"ok": False, "err": str(e)}
    if a == "persist_decode":
        # idempotently add lte_decode loop launch to module service.sh
        try:
            sp = "/data/adb/modules/tb-x704v-stage2/service.sh"
            with open(sp, "r", encoding="utf-8") as fh:
                src = fh.read()
            if "lte_decode" not in src:
                src += (
                    "\npgrep -f lte_decode >/dev/null || {\n"
                    "  setsid sh -c 'chroot /data/local/linux /usr/bin/python3 -u /root/deck/lte_decode.py >> /data/local/deck.log 2>&1' </dev/null >/dev/null 2>&1 &\n"
                    '  echo "lte_decode launched pid=$!"\n}\n'
                )
                with open(sp, "w", encoding="utf-8") as fh:
                    fh.write(src)
                config.evt("CTRL", "service.sh updated: lte_decode boot-launch added")
                return {"ok": True, "updated": True}
            return {"ok": True, "updated": False}
        except OSError as e:
            _LOG.warning("do_action.persist_decode", e)
            return {"ok": False, "err": str(e)}
    if a == "selfpull":
        out = []
        for name in (
            "lte_decode.py",
            "deck_server.py",
            "usb_pull.py",
            "rf_collector.py",
            "rf_watchdog.py",
            "lte_watch.py",
            "index.html",
        ):
            try:
                with urllib.request.urlopen("http://127.0.0.1:8099/" + name, timeout=20) as resp:
                    d = resp.read()
                with open("/root/deck/" + name, "wb") as fh:
                    fh.write(d)
                out.append([name, len(d)])
            except (OSError, urllib.error.URLError) as e:
                _LOG.warning("do_action.selfpull", e, context=name)
                out.append([name, str(e)[:80]])
        config.evt("CTRL", "selfpull: " + str(out)[:180])
        return {"ok": True, "pulled": out}
    if a == "readf":
        # diagnostics: return first 900 chars of a whitelisted state file
        f = p.get("file", "")
        ok = (
            "edge-core/lte_state.json",
            "edge-core/decoded_cells.json",
            "edge-core/decode_state.json",
            "edge-core/watchdog_state.json",
        )
        if not any(k in f and ".." not in f for k in ok):
            return {"ok": False, "err": "not whitelisted"}
        try:
            target = "/data/adb/" + f if not f.startswith("/") else f
            with open(target, "r", encoding="utf-8", errors="replace") as fh:
                d = fh.read()
            return {"ok": True, "len": len(d), "head": d[:900]}
        except OSError as e:
            _LOG.warning("do_action.readf", e, context=f)
            return {"ok": False, "err": str(e)}
    if a == "webhook":
        if not config.WEBHOOK_URL:
            return {"ok": False, "err": "no webhook configured"}
        req = urllib.request.Request(
            config.WEBHOOK_URL,
            data=json.dumps({"tablet": "TB-X704V", "ts": time.time()}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5):
            pass
        config.evt("CTRL", "webhook fired")
        return {"ok": True}
    return {"ok": False}


def op_active():
    adir = os.path.join(config.DECK_DIR, "assets")
    os.makedirs(adir, exist_ok=True)
    ap = os.path.join(adir, "active.json")
    default = {
        "id": "default",
        "name": "RECON01",
        "video": "/assets/operator_splash.mp4",
        "portrait": "/assets/operator_hud.png",
        "source": "local",
    }
    try:
        with open(ap, "r", encoding="utf-8") as fh:
            d = json.loads(fh.read())
        default.update(d)
    except (OSError, json.JSONDecodeError) as exc:
        _LOG.debug("op_active", exc, context=ap)
    return default


def op_list():
    adir = os.path.join(config.DECK_DIR, "assets")
    os.makedirs(adir, exist_ok=True)
    items = []
    for fn in sorted(os.listdir(adir)):
        if fn.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
            items.append(
                {
                    "name": os.path.splitext(fn)[0].upper(),
                    "portrait": "/assets/" + fn,
                    "video": "/assets/operator_splash.mp4" if fn == "operator_hud.png" else "",
                }
            )
    key_file = os.path.join(config.DECK_DIR, "xai.key")
    has_key_file = False
    if os.path.isfile(key_file):
        try:
            with open(key_file, "r", encoding="utf-8") as kf:
                has_key_file = bool(kf.read().strip())
        except OSError as exc:
            _LOG.debug("op_list.key_file", exc, context=key_file)
    grok_ready = bool(os.environ.get("XAI_API_KEY") or has_key_file)
    return {"active": op_active(), "items": items, "grok_ready": grok_ready}


def op_select(p):
    adir = os.path.join(config.DECK_DIR, "assets")
    os.makedirs(adir, exist_ok=True)
    cur = op_active()
    if "portrait" in p:
        cur["portrait"] = p["portrait"]
    if "video" in p:
        cur["video"] = p["video"]
    if "name" in p:
        cur["name"] = p["name"]
    cur["source"] = p.get("source", "local")
    with open(os.path.join(adir, "active.json"), "w", encoding="utf-8") as af:
        af.write(json.dumps(cur))
    return {"ok": True, "active": cur}


def op_generate(p):
    prompt = (p.get("prompt") or "").strip()
    if not prompt:
        return {"ok": False, "err": "prompt required"}
    key_file = os.path.join(config.DECK_DIR, "xai.key")
    api_key = (p.get("api_key") or "").strip()
    if api_key and p.get("save_key", True):
        try:
            with open(key_file, "w", encoding="utf-8") as kf:
                kf.write(api_key + "\n")
            os.chmod(key_file, 0o600)
        except OSError as exc:
            _LOG.warning("op_generate.save_key", exc, context=key_file)
    if not api_key:
        api_key = os.environ.get("XAI_API_KEY", "").strip()
    if not api_key and os.path.isfile(key_file):
        with open(key_file, "r", encoding="utf-8") as kf:
            api_key = kf.read().strip()
    if not api_key:
        return {
            "ok": False,
            "needs_key": True,
            "err": "XAI_API_KEY not configured (enter key below or write /root/deck/xai.key)",
        }
    styled = (
        "High-budget cel-shaded cyberpunk anime operator portrait, waist-up centered, "
        + prompt
        + ", pure #000000 pitch black background with clean dark edges, electric cyan #2dccd3 and magenta #e21b79 rim lighting, "
        "tactical glossy black techwear bodysuit, NO text, NO HUD overlays, NO watermarks, NO letters"
    )
    model = p.get("model") or "grok-2-image"
    body = json.dumps({"model": model, "prompt": styled, "n": 1, "response_format": "b64_json"}).encode()
    req = urllib.request.Request(
        "https://api.x.ai/v1/images/generations",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + api_key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            res = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return {"ok": False, "err": f"xAI HTTP {e.code}: " + e.read().decode("utf-8", "ignore")[:220]}
    except Exception as e:
        _LOG.warning("op_generate.request", e)
        return {"ok": False, "err": f"xAI request failed: {e}"}
    data_list = res.get("data") or []
    if not data_list:
        return {"ok": False, "err": "empty image response from xAI"}
    item = data_list[0]
    raw = None
    if item.get("b64_json"):
        raw = base64.b64decode(item["b64_json"])
    elif item.get("url"):
        with urllib.request.urlopen(item["url"], timeout=30) as ir:
            raw = ir.read()
    if not raw:
        return {"ok": False, "err": "no image bytes returned"}
    adir = os.path.join(config.DECK_DIR, "assets")
    os.makedirs(adir, exist_ok=True)
    ts = int(time.time())
    fn = f"grok_{ts}.png"
    fp = os.path.join(adir, fn)
    with open(fp, "wb") as out:
        out.write(raw)
    active = {
        "id": f"grok_{ts}",
        "name": (p.get("name") or f"GROK-{str(ts)[-4:]}").upper(),
        "video": "",
        "portrait": "/assets/" + fn,
        "source": "grok",
        "prompt": prompt,
    }
    with open(os.path.join(adir, "active.json"), "w", encoding="utf-8") as af:
        af.write(json.dumps(active))
    return {"ok": True, "active": active, "grok_ready": True}


def ack_set(p):
    aid = str(p.get("id", ""))
    st = str(p.get("state", "ACK"))
    d = acks_get()
    d[aid] = st
    tmp = config.ACKS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as af:
        af.write(json.dumps(d))
    os.replace(tmp, config.ACKS_FILE)
    return {"ok": True, "acks": d}


def append_actlog(p, res):
    try:
        with open("/data/local/actlog.jsonl", "a", encoding="utf-8") as af:
            af.write(
                json.dumps(
                    {
                        "ts": time.time(),
                        "action": p.get("action"),
                        "params": {k: str(v)[:80] for k, v in p.items() if k != "action"},
                        "result": res,
                    }
                )
                + "\n"
            )
    except OSError as exc:
        _LOG.debug("append_actlog", exc)


def ui_watch_paths():
    return (
        os.path.join(config.DECK_DIR, "index.html"),
        os.path.join(config.STATIC_DIR, "styles.css"),
        os.path.join(config.STATIC_DIR, "app.js"),
    )


def ui_mtimes(watch_paths=None):
    paths = watch_paths if watch_paths is not None else ui_watch_paths()
    mtimes = {}
    for path in paths:
        try:
            mtimes[path] = os.path.getmtime(path)
        except OSError:
            mtimes[path] = None
    return mtimes


def kiosk_watch_tick(last_mtimes, env, watch_paths=None, runner=subprocess.run, sleep_fn=time.sleep):
    """Run one hot-reload / freeze-detection pass. Returns (current_mtimes, reloaded)."""
    cur = ui_mtimes(watch_paths)
    need = False
    if last_mtimes is not None and cur != last_mtimes:
        changed = [os.path.basename(p) for p, mt in cur.items() if last_mtimes.get(p) != mt]
        need = True
        config.evt("KIOSK", "hot-reload (" + ",".join(changed) + " changed)")
    if config.LAST_KIOSK_TS[0] and time.time() - config.LAST_KIOSK_TS[0] > 300:
        need = True
        config.evt("KIOSK", "auto-restart (silent 5m)")
    if need:
        runner(["/system/bin/am", "force-stop", "com.local.deckkiosk"], env=env)
        config.LAST_KIOSK_TS[0] = time.time()
        sleep_fn(2)
        runner(["/system/bin/input", "keyevent", "224"], env=env)
        runner(["/system/bin/wm", "dismiss-keyguard"], env=env)
        runner(["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"], env=env)
    return cur, need


def kiosk_watch_loop(poll_interval=20, watch_paths=None):
    """Watch index.html, static/styles.css, and static/app.js for changes and reload kiosk."""
    env = dict(os.environ)
    env["PATH"] = "/system/bin:" + env.get("PATH", "")
    last = None
    while True:
        try:
            last, _ = kiosk_watch_tick(last, env, watch_paths=watch_paths)
        except Exception as e:
            _LOG.warning("kiosk_watch_loop", e)
            config.evt("KIOSK", f"watch err: {e}")
        time.sleep(poll_interval)
