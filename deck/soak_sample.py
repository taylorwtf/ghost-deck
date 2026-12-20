import glob, os, sys, time

PATS = ["deck_server", "rf_collector", "rf_watchdog", "lte_watch", "qcsuper"]
OUT = "/data/adb/edge-core/soak.log"
MAX_LOG_BYTES = int(os.environ.get("SOAK_LOG_MAX_BYTES", str(2 * 1024 * 1024)))
LOG_BACKUPS = int(os.environ.get("SOAK_LOG_BACKUPS", "2"))

for _p in (os.path.dirname(os.path.abspath(__file__)), "/root/deck"):
    if _p and _p not in sys.path:
        sys.path.insert(0, _p)
from state_io import RotatingJsonlWriter


def collect_sample():
    ts = time.strftime("%F %T")
    total, rows = 0, []
    for p in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            with open(p) as fh:
                cl = fh.read().replace("\0", " ")
        except Exception:
            continue
        if not any(x in cl for x in PATS):
            continue
        pid = p.split("/")[2]
        try:
            with open("/proc/%s/status" % pid) as fh:
                st = fh.read()
            rss = int([l for l in st.splitlines() if l.startswith("VmRSS")][0].split()[1])
            total += rss
            rows.append("%s=%dK" % (pid, rss))
        except Exception:
            pass
    with open("/proc/meminfo") as fh:
        mi = dict(l.split(":", 1) for l in fh.read().splitlines() if ":" in l)
    avail = int(mi["MemAvailable"].split()[0]) // 1024
    return "%s TOTPIL=%dK avail=%dM %s\n" % (ts, total, avail, " ".join(rows))


def write_sample(line, path=None, max_bytes=None, backup_count=None):
    target = OUT if path is None else path
    limit = MAX_LOG_BYTES if max_bytes is None else max_bytes
    backups = LOG_BACKUPS if backup_count is None else backup_count
    writer = RotatingJsonlWriter(
        target,
        max_bytes=limit,
        backup_count=backups,
        keep_open=False,
    )
    if not line.endswith("\n"):
        line = line + "\n"
    return writer.write(line)


def main():
    for _i in range(23):
        write_sample(collect_sample())
        time.sleep(60)


if __name__ == "__main__":
    main()
