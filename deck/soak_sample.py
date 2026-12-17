import glob, time
from server.logging_util import RateLimitedLogger

_LOG = RateLimitedLogger("deck.soak_sample", interval=60.0)
PATS = ["deck_server", "rf_collector", "rf_watchdog", "lte_watch", "qcsuper"]
OUT = "/data/adb/edge-core/soak.log"
for i in range(23):
    ts = time.strftime("%F %T")
    total, rows = 0, []
    for p in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as fh:
                cl = fh.read().replace("\0", " ")
        except OSError as exc:
            _LOG.debug("cmdline", exc, context=p)
            continue
        if not any(x in cl for x in PATS):
            continue
        pid = p.split("/")[2]
        try:
            with open("/proc/%s/status" % pid, "r", encoding="utf-8", errors="replace") as fh:
                st = fh.read()
            rss = int([l for l in st.splitlines() if l.startswith("VmRSS")][0].split()[1])
            total += rss
            rows.append("%s=%dK" % (pid, rss))
        except (OSError, IndexError, ValueError) as exc:
            _LOG.debug("status", exc, context=pid)
    with open("/proc/meminfo", "r", encoding="utf-8", errors="replace") as fh:
        mi = dict(l.split(":", 1) for l in fh.read().splitlines() if ":" in l)
    avail = int(mi["MemAvailable"].split()[0]) // 1024
    with open(OUT, "a") as f:
        f.write("%s TOTPIL=%dK avail=%dM %s\n" % (ts, total, avail, " ".join(rows)))
    time.sleep(60)
