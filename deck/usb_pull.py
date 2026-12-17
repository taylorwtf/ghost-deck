import json, os, re, subprocess, sys, time, urllib.request

_DECK_DIR = os.path.dirname(os.path.abspath(__file__))
if _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)
from atomic_io import atomic_write_bytes, atomic_write_json

BASE = "http://127.0.0.1:8099/"          # adb-reversed i9 http.server
OUT = "/root/deck/lte/usb_ring"
CAP = 250 * 1024 * 1024
os.makedirs(OUT, exist_ok=True)

def listing():
    try:
        html = urllib.request.urlopen(BASE, timeout=8).read().decode()
        return re.findall(r'href="([^"/]+?)"', html)
    except Exception as e:
        return None

def sync():
    files = listing()
    if files is None:
        subprocess.run(["adb", "devices"], check=False) if False else None
        return "channel_down"
    got = 0
    for f in files:
        if f.endswith((".pcap", ".dlf")) and not os.path.exists(os.path.join(OUT, f)):
            try:
                data = urllib.request.urlopen(BASE + f, timeout=60).read()
                atomic_write_bytes(os.path.join(OUT, f), data)
                got += 1
            except Exception:
                pass
    # cap
    fs = sorted((os.path.join(OUT, x) for x in os.listdir(OUT)), key=os.path.getmtime, reverse=True)
    tot = 0
    for p in fs:
        tot += os.path.getsize(p)
        if tot > CAP:
            try: os.unlink(p)
            except OSError: pass
    atomic_write_json("/data/adb/edge-core/usb_pull_state.json",
                      {"ts": time.strftime("%FT%T%z"), "pulled": got,
                       "files": len(os.listdir(OUT))})
    return got

while True:
    sync()
    time.sleep(45)
