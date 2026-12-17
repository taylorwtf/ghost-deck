import json, os, re, shutil, subprocess, time, urllib.request

BASE = "http://127.0.0.1:8099/"          # adb-reversed i9 http.server
OUT = "/root/deck/lte/usb_ring"
STATE_FILE = "/data/adb/edge-core/usb_pull_state.json"
CAP = 250 * 1024 * 1024

def listing():
    try:
        with urllib.request.urlopen(BASE, timeout=8) as resp:
            html = resp.read().decode()
        return re.findall(r'href="([^"/]+?)"', html)
    except Exception:
        return None

def sync():
    os.makedirs(OUT, exist_ok=True)
    files = listing()
    if files is None:
        subprocess.run(["adb", "devices"], check=False) if False else None
        return "channel_down"
    got = 0
    for f in files:
        if f.endswith((".pcap", ".dlf")) and not os.path.exists(os.path.join(OUT, f)):
            tmp = os.path.join(OUT, f + ".part")
            try:
                with urllib.request.urlopen(BASE + f, timeout=60) as resp:
                    expected = resp.headers.get("Content-Length")
                    with open(tmp, "wb") as fh:
                        shutil.copyfileobj(resp, fh, 65536)
                    if expected is not None and os.path.getsize(tmp) != int(expected):
                        raise IOError("incomplete download")
                os.rename(tmp, os.path.join(OUT, f))
                got += 1
            except Exception:
                try: os.unlink(tmp)
                except OSError: pass
    # cap
    fs = sorted((os.path.join(OUT, x) for x in os.listdir(OUT)), key=os.path.getmtime, reverse=True)
    tot = 0
    for p in fs:
        tot += os.path.getsize(p)
        if tot > CAP:
            try: os.unlink(p)
            except OSError: pass
    with open(STATE_FILE, "w") as f:
        json.dump({"ts": time.strftime("%FT%T%z"), "pulled": got,
                   "files": len(os.listdir(OUT))}, f)
    return got

if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    while True:
        sync()
        time.sleep(45)
