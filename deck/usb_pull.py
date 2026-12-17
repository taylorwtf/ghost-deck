import hashlib, json, os, re, sqlite3, subprocess, time, urllib.request

BASE = "http://127.0.0.1:8099/"          # adb-reversed i9 http.server
OUT = "/root/deck/lte/usb_ring"
RFDB = "/root/deck/rf.db"
STATE_FILE = "/data/adb/edge-core/usb_pull_state.json"
CAP = 250 * 1024 * 1024

def _record_manifest(name, size, sha):
    c = None
    try:
        c = sqlite3.connect(RFDB, timeout=10)
        c.execute(
            "CREATE TABLE IF NOT EXISTS ring_manifest"
            "(path TEXT PRIMARY KEY,size INTEGER,sha TEXT,ts REAL)"
        )
        c.execute(
            "INSERT OR REPLACE INTO ring_manifest(path, size, sha, ts) VALUES(?,?,?,?)",
            (name, size, sha, time.time()),
        )
        c.commit()
    finally:
        if c is not None:
            c.close()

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
        dest = os.path.join(OUT, f)
        if f.endswith((".pcap", ".dlf")) and not os.path.exists(dest):
            tmp = os.path.join(OUT, f + ".part")
            try:
                data = urllib.request.urlopen(BASE + f, timeout=60).read()
                with open(tmp, "wb") as fh: fh.write(data)
                os.rename(tmp, dest)
                sha = hashlib.sha256(data).hexdigest()
                _record_manifest(f, len(data), sha)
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
    while True:
        sync()
        time.sleep(45)
