import json, os, re, subprocess, time, urllib.request

BASE = "http://127.0.0.1:8099/"          # adb-reversed i9 http.server
OUT = "/root/deck/lte/usb_ring"
STATE = "/data/adb/edge-core/usb_pull_state.json"
CAP = 250 * 1024 * 1024

def listing():
    try:
        with urllib.request.urlopen(BASE, timeout=8) as resp:
            html = resp.read().decode()
        return re.findall(r'href="([^"/]+?)"', html)
    except Exception:
        return None

def remote_size(filename):
    req = urllib.request.Request(BASE + filename, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            cl = resp.headers.get("Content-Length")
            return int(cl) if cl is not None else None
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
        if not f.endswith((".pcap", ".dlf")):
            continue
        dst = os.path.join(OUT, f)
        if os.path.exists(dst):
            rsize = remote_size(f)
            try:
                lsize = os.path.getsize(dst)
            except OSError:
                lsize = -1
            if rsize is None or rsize <= lsize:
                continue
        tmp = os.path.join(OUT, f + ".part")
        try:
            with urllib.request.urlopen(BASE + f, timeout=60) as resp:
                data = resp.read()
            with open(tmp, "wb") as fh:
                fh.write(data)
                fh.flush()
            os.replace(tmp, dst)
            got += 1
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    # cap (protect newest local file)
    fs = sorted(
        (os.path.join(OUT, x) for x in os.listdir(OUT) if not x.endswith(".part")),
        key=lambda p: (os.path.getmtime(p), p),
        reverse=True,
    )
    tot = 0
    for idx, p in enumerate(fs):
        try:
            tot += os.path.getsize(p)
        except OSError:
            continue
        if idx > 0 and tot > CAP:
            try:
                os.unlink(p)
            except OSError:
                pass
    state_dir = os.path.dirname(STATE)
    if state_dir:
        os.makedirs(state_dir, exist_ok=True)
    tmp_state = STATE + ".tmp"
    with open(tmp_state, "w") as f:
        json.dump(
            {
                "ts": time.strftime("%FT%T%z"),
                "pulled": got,
                "files": len(os.listdir(OUT)),
            },
            f,
        )
        f.flush()
    os.replace(tmp_state, STATE)
    return got

if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    while True:
        sync()
        time.sleep(45)
