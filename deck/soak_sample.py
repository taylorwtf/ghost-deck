import glob, time
PATS = ["deck_server", "rf_collector", "rf_watchdog", "lte_watch", "qcsuper"]
OUT = "/data/adb/edge-core/soak.log"
for i in range(23):
    ts = time.strftime("%F %T")
    total, rows = 0, []
    for p in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            cl = open(p).read().replace("\0", " ")
        except Exception:
            continue
        if not any(x in cl for x in PATS):
            continue
        pid = p.split("/")[2]
        try:
            st = open("/proc/%s/status" % pid).read()
            rss = int([l for l in st.splitlines() if l.startswith("VmRSS")][0].split()[1])
            total += rss
            rows.append("%s=%dK" % (pid, rss))
        except Exception:
            pass
    mi = dict(l.split(":", 1) for l in open("/proc/meminfo").read().splitlines() if ":" in l)
    avail = int(mi["MemAvailable"].split()[0]) // 1024
    with open(OUT, "a") as f:
        f.write("%s TOTPIL=%dK avail=%dM %s\n" % (ts, total, avail, " ".join(rows)))
    time.sleep(60)
