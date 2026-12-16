#!/usr/bin/env python3
# deck_cycle.py <daemon_abs_path> — stop exactly the python proc for one daemon;
# supervisor relaunches within 20s. Never touches boot wrappers or itself.
import os, sys, signal

path = sys.argv[1]
needle = "/usr/bin/python3 -u %s " % path
for pid in os.listdir("/proc"):
    if not pid.isdigit() or int(pid) == os.getpid():
        continue
    try:
        c = open("/proc/%s/cmdline" % pid, "rb").read().replace(b"\0", b" ").decode("utf8", "ignore")
    except Exception:
        continue
    if c == needle:
        os.kill(int(pid), signal.SIGTERM)
        print("STOPPED %s pid=%s" % (path, pid))
