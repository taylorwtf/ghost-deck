import json, os, re, subprocess, time, urllib.request

BASE = "http://127.0.0.1:8099/"          # adb-reversed i9 http.server
OUT = "/root/deck/lte/usb_ring"
CAP = 250 * 1024 * 1024
STATE_F = "/data/adb/edge-core/usb_pull_state.json"

def listing():
    try:
        html = urllib.request.urlopen(BASE, timeout=8).read().decode()
        return re.findall(r'href="([^"/]+?)"', html)
    except Exception as e:
        return None

def sync():
    os.makedirs(OUT, exist_ok=True)
    files = listing()
    if files is None:
        subprocess.run(["adb", "devices"], check=False) if False else None
        return "channel_down"
    got = 0
    for f in files:
        if not f.endswith((".pcap", ".dlf")):
            continue
        dst = os.path.join(OUT, f)
        need_pull = not os.path.exists(dst)
        if not need_pull:
            local_sz = os.path.getsize(dst)
            remote_sz = None
            try:
                req = urllib.request.Request(BASE + f, method="HEAD")
                with urllib.request.urlopen(req, timeout=8) as resp:
                    cl = resp.headers.get("Content-Length")
                    if cl is not None:
                        remote_sz = int(cl)
            except Exception:
                remote_sz = None
            if remote_sz is None or remote_sz > local_sz:
                need_pull = True
        if need_pull:
            tmp = os.path.join(OUT, f + ".part")
            try:
                with urllib.request.urlopen(BASE + f, timeout=60) as resp:
                    data = resp.read()
                with open(tmp, "wb") as fh:
                    fh.write(data)
                os.replace(tmp, dst)
                got += 1
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
    # cap
    fs = sorted((os.path.join(OUT, x) for x in os.listdir(OUT)), key=os.path.getmtime, reverse=True)
    tot = 0
    for p in fs:
        tot += os.path.getsize(p)
        if tot > CAP:
            try: os.unlink(p)
            except OSError: pass
    state_dir = os.path.dirname(STATE_F)
    if state_dir:
        os.makedirs(state_dir, exist_ok=True)
    with open(STATE_F, "w") as f:
        json.dump({"ts": time.strftime("%FT%T%z"), "pulled": got,
                   "files": len(os.listdir(OUT))}, f)
    return got

if __name__ == "__main__":
    while True:
        sync()
        time.sleep(45)
