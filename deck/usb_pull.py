import json, os, re, subprocess, time, urllib.request

try:
    from daemon_runner import DaemonRunner, atomic_write_json, safe_listdir_stats
except ImportError:
    from deck.daemon_runner import DaemonRunner, atomic_write_json, safe_listdir_stats

BASE = "http://127.0.0.1:8099/"          # adb-reversed i9 http.server
OUT = "/root/deck/lte/usb_ring"
STATE = "/data/adb/edge-core/usb_pull_state.json"
CAP = 250 * 1024 * 1024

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
        if f.endswith((".pcap", ".dlf")) and not os.path.exists(os.path.join(OUT, f)):
            tmp = os.path.join(OUT, f + ".part")
            try:
                data = urllib.request.urlopen(BASE + f, timeout=60).read()
                with open(tmp, "wb") as fh: fh.write(data)
                os.rename(tmp, os.path.join(OUT, f))
                got += 1
            except Exception:
                try: os.unlink(tmp)
                except OSError: pass
    # cap (TOCTOU-safe: ignore files that vanish between listdir and stat/unlink)
    entries = safe_listdir_stats(OUT)
    entries.sort(key=lambda e: e.mtime, reverse=True)
    tot = 0
    for entry in entries:
        tot += entry.size
        if tot > CAP:
            try:
                os.unlink(entry.path)
            except OSError:
                pass
    atomic_write_json(STATE, {
        "ts": time.strftime("%FT%T%z"),
        "pulled": got,
        "files": len(os.listdir(OUT)),
    })
    return got


def main(runner=None):
    if runner is None:
        runner = DaemonRunner(
            name="usb_pull",
            cycle_fn=sync,
            interval_s=45,
            backoff_base_s=2.0,
            backoff_max_s=60.0,
        )
    return runner.run()


if __name__ == "__main__":
    main()
