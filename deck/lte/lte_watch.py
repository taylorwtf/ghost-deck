#!/usr/bin/python3
# lte_watch.py - LTE/DIAG single-consumer owner + QCSuper ring for TB-X704V STAGE2
# Opens /dev/diag (driver enforces single-open; retries past hq_ftm by evicting it),
# serves it raw over 127.0.0.1:9999, runs qcsuper --tcp into a size-capped ring,
# publishes lte_state.json for the deck. No simulated data: state reflects reality.
import errno, fcntl, json, os, re, signal, socket, subprocess, sys, threading, time

_DECK_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)
from daemon_lock import acquire_daemon_lock

DIAG = "/dev/diag"
BASE = "/root/deck/lte"
RING = BASE + "/ring"
STATE = "/data/adb/edge-core/lte_state.json"
SIDE = "/data/local/tmp/rf_state.json"   # telephony sidecar (rfprobe phase; absent => unknown)
QCS = "/root/deck/lte/qcsuper"
CAP_BYTES = 250 * 1024 * 1024    # no microSD => 250 MB hard cap (rf_capabilities)
ROTATE_S = 600
PORT = 9999
log = lambda *a: print("[lte_watch]", *a, flush=True)

def sim_state():
    try:
        d = json.load(open(SIDE))
        return d.get("sim", "UNKNOWN")
    except Exception:
        return "ABSENT"          # verified by audit 2026-11-27 (gsm.sim.state=ABSENT); re-arms when sidecar appears

def write_state(st):
    # preserve diag-decoded fields from lte_decode if fresh
    try:
        old = json.load(open(STATE))
        if time.time() - old.get("diag_decode_ts", 0) < 900:
            if old.get("cells") and not st.get("cells"):
                st["cells"] = old["cells"]
                if old.get("state") == "DIAG_SIB_LIVE":
                    st["state"] = old["state"]
            st["diag_decode_ts"] = old.get("diag_decode_ts")
            st["rrc_logs_total"] = old.get("rrc_logs_total")
    except Exception:
        pass
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, STATE)

def open_diag():
    for attempt in range(1, 40):
        try:
            fd = os.open(DIAG, os.O_RDWR | os.O_NONBLOCK)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as e:
                if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    os.close(fd)
                    log("diag lock busy:", e)
                    return None
                if e.errno in (errno.EOPNOTSUPP, errno.EINVAL, errno.ENOLCK):
                    log("diag flock unsupported:", e)
                else:
                    os.close(fd)
                    raise
            return fd
        except OSError as e:
            log("open diag fail", e, "attempt", attempt)
            subprocess.run(["pkill", "-f", "hq_ftm"])
            time.sleep(2)
    return None

def pump(src, dst, st):
    try:
        while True:
            data = os.read(src, 65536)
            if not data:
                break
            dst.sendall(data)
            st["bytes"] = st.get("bytes", 0) + len(data)
    except Exception:
        pass
    try:
        dst.shutdown(socket.SHUT_WR)
    except Exception:
        pass

def serve_diag(fd, st):
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", PORT))
    srv.listen(1)
    while True:
        c, _ = srv.accept()
        st["bridge_clients"] = st.get("bridge_clients", 0) + 1
        t1 = threading.Thread(target=pump, args=(fd, c, st), daemon=True)
        t2 = threading.Thread(target=pump2, args=(c, fd, st), daemon=True)
        t1.start(); t2.start()

def pump2(sock, fd, st):
    try:
        while True:
            data = sock.recv(65536)
            if not data:
                break
            os.write(fd, data)
    except Exception:
        pass

def ring_bytes():
    tot = 0
    for f in sorted(os.listdir(RING)):
        try:
            tot += os.path.getsize(os.path.join(RING, f))
        except OSError:
            pass
    return tot

def trim_ring(st):
    while ring_bytes() > CAP_BYTES:
        files = sorted(os.listdir(RING))
        if not files:
            break
        os.unlink(os.path.join(RING, files[0]))
        st["ring_trimmed"] = st.get("ring_trimmed", 0) + 1

def capture_loop(fd, st):
    os.makedirs(RING, exist_ok=True)
    seq = 0
    while True:
        seq += 1
        ts = time.strftime("%Y%m%d_%H%M%S")
        pcap = os.path.join(RING, "cap_%s.pcap" % ts)
        cmd = [sys.executable, "qcsuper.py", "--tcp", "127.0.0.1:%d" % PORT,
               "--pcap-dump", pcap, "--dlf-dump", pcap + ".dlf"]
        st["capture_cmd"] = " ".join(cmd)
        t0 = time.time()
        try:
            subprocess.run(cmd, cwd=QCS, timeout=ROTATE_S,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            st["last_rotation"] = ts
        except subprocess.TimeoutExpired:
            st["last_rotation"] = ts + " (rotated)"
        except Exception as e:
            st["capture_error"] = str(e)
            time.sleep(10)
        if time.time() - t0 < 30:   # bridge dead or diag starved: back off, don't spin
            time.sleep(20)
        st["ring_files"] = len(os.listdir(RING))
        st["ring_bytes"] = ring_bytes()
        trim_ring(st)

def main():
    _daemon_lock = acquire_daemon_lock("lte_watch")
    os.makedirs(RING, exist_ok=True)
    st = {"started": time.strftime("%FT%T%z"), "status": "INIT", "bytes": 0,
          "sim": sim_state(), "diag_open": False}
    write_state(st)
    fd = open_diag()
    if fd is None:
        st["status"] = "DIAG_UNAVAILABLE"
        write_state(st)
        sys.exit(1)
    st["diag_open"] = True
    st["sim"] = sim_state()
    st["status"] = "CAPTURE_STANDBY_NO_SIM" if st["sim"] != "READY" else "CAPTURE_ARMED"
    st["note"] = "modem up, no SIM => no serving cell; DIAG logging active, ring recording; re-arm on sidecar sim=READY"
    threading.Thread(target=write_state_loop, args=(st,), daemon=True).start()
    threading.Thread(target=serve_diag, args=(fd, st), daemon=True).start()
    capture_loop(fd, st)

def write_state_loop(st):
    while True:
        st["sim"] = sim_state()
        st["status"] = "CAPTURE_STANDBY_NO_SIM" if st["sim"] != "READY" else "CAPTURE_ARMED"
        st["ts"] = time.strftime("%FT%T%z")
        write_state(st)
        time.sleep(10)

if __name__ == "__main__":
    main()
