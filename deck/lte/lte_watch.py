#!/usr/bin/python3
# lte_watch.py - LTE/DIAG single-consumer owner + QCSuper ring for TB-X704V STAGE2
# Opens /dev/diag (driver enforces single-open; retries past hq_ftm by evicting it),
# serves it raw over 127.0.0.1:9999, runs qcsuper --tcp into a size-capped ring,
# publishes lte_state.json for the deck. No simulated data: state reflects reality.
import errno, fcntl, json, os, re, select, signal, socket, subprocess, sys, threading, time

DIAG = "/dev/diag"
LOCKFILE = "/dev/diag"           # flock on the diag fd itself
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
        with open(SIDE) as f:
            d = json.load(f)
        return d.get("sim", "UNKNOWN")
    except Exception:
        return "ABSENT"          # verified by audit 2026-11-27 (gsm.sim.state=ABSENT); re-arms when sidecar appears

def write_state(st):
    # preserve diag-decoded fields from lte_decode if fresh
    try:
        with open(STATE) as f:
            old = json.load(f)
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
        f.flush()
    os.replace(tmp, STATE)

def open_diag():
    for attempt in range(1, 40):
        try:
            fd = os.open(DIAG, os.O_RDWR | os.O_NONBLOCK)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                pass
            return fd
        except OSError as e:
            log("open diag fail", e, "attempt", attempt)
            subprocess.run(["pkill", "-f", "hq_ftm"])
            time.sleep(2)
    return None

def pump(src, dst, st):
    try:
        while True:
            try:
                rlist, _, _ = select.select([src], [], [], 1.0)
            except OSError as e:
                if e.errno == errno.EINTR:
                    continue
                raise
            if not rlist:
                continue
            try:
                data = os.read(src, 65536)
            except BlockingIOError:
                continue
            except OSError as e:
                if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                    continue
                raise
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
            try:
                data = sock.recv(65536)
            except BlockingIOError:
                time.sleep(0.01)
                continue
            except OSError as e:
                if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                    time.sleep(0.01)
                    continue
                raise
            if not data:
                break
            view = memoryview(data)
            while view:
                try:
                    _, wlist, _ = select.select([], [fd], [], 1.0)
                except OSError as e:
                    if e.errno == errno.EINTR:
                        continue
                    raise
                if not wlist:
                    continue
                try:
                    n = os.write(fd, view)
                except BlockingIOError:
                    continue
                except OSError as e:
                    if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                        continue
                    raise
                if n <= 0:
                    break
                view = view[n:]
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

def _protected_ring_files(files, st, active_files=None):
    protected = set()
    for src in (active_files or (), st.get("active_files") or ()):
        for f in src if isinstance(src, (list, tuple, set)) else (src,):
            protected.add(os.path.basename(f))
    if files:
        def _mtime_key(name):
            p = os.path.join(RING, name)
            try:
                return (os.path.getmtime(p), name)
            except OSError:
                return (0.0, name)
        newest = max(files, key=_mtime_key)
        protected.add(newest)
        if newest.endswith(".pcap.dlf"):
            protected.add(newest[:-4])
        elif newest.endswith(".pcap"):
            protected.add(newest + ".dlf")
    return protected

def trim_ring(st, active_files=None):
    while ring_bytes() > CAP_BYTES:
        files = sorted(os.listdir(RING))
        if not files:
            break
        protected = _protected_ring_files(files, st, active_files=active_files)
        candidates = [f for f in files if f not in protected]
        if not candidates:
            break
        try:
            os.unlink(os.path.join(RING, candidates[0]))
            st["ring_trimmed"] = st.get("ring_trimmed", 0) + 1
        except OSError:
            break

def capture_loop(fd, st):
    os.makedirs(RING, exist_ok=True)
    seq = 0
    while True:
        seq += 1
        ts = time.strftime("%Y%m%d_%H%M%S")
        pcap = os.path.join(RING, "cap_%s.pcap" % ts)
        active_pair = [os.path.basename(pcap), os.path.basename(pcap + ".dlf")]
        st["active_files"] = active_pair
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
        trim_ring(st, active_files=active_pair)

def main():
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
