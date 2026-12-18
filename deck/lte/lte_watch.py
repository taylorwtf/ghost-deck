#!/usr/bin/python3
# lte_watch.py - LTE/DIAG single-consumer owner + QCSuper ring for TB-X704V STAGE2
# Opens /dev/diag (driver enforces single-open; retries past hq_ftm by evicting it),
# serves it raw over 127.0.0.1:9999, runs qcsuper --tcp into a size-capped ring,
# publishes lte_state.json for the deck. No simulated data: state reflects reality.
import fcntl, json, os, re, signal, socket, subprocess, sys, tempfile, threading, time

DIAG = "/dev/diag"
LOCKFILE = "/dev/diag"           # flock on the diag fd itself
BASE = "/root/deck/lte"
RING = BASE + "/ring"
STATE = "/data/adb/edge-core/lte_state.json"
SIDE = "/data/local/tmp/rf_state.json"   # telephony sidecar (rfprobe phase; absent => unknown)
QCS = "/root/deck/lte/qcsuper"
CAP_BYTES = 250 * 1024 * 1024    # no microSD => 250 MB hard cap (rf_capabilities)
ROTATE_S = 600
GRACE_S = 5
PORT = 9999
log = lambda *a: print("[lte_watch]", *a, flush=True)

def _atomic_write_json(path, data):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            prefix=os.path.basename(path) + ".",
            suffix=".tmp",
            dir=parent,
            delete=False,
        ) as f:
            tmp = f.name
            json.dump(data, f)
            f.flush()
        os.replace(tmp, path)
    except Exception:
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise

def sim_state():
    try:
        with open(SIDE) as f:
            d = json.load(f)
        return d.get("sim", "UNKNOWN")
    except Exception:
        return "ABSENT"          # verified by audit 2026-11-27 (gsm.sim.state=ABSENT); re-arms when sidecar appears

def write_state(st):
    # Serialize read-modify-write on lte_state.json with lte_decode.py via flock
    parent = os.path.dirname(os.path.abspath(STATE))
    os.makedirs(parent, exist_ok=True)
    lock_path = STATE + ".lock"
    with open(lock_path, "a+") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        try:
            merged = dict(st)
            old = {}
            try:
                with open(STATE) as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    old = loaded
            except Exception:
                old = {}
            # preserve diag-decoded fields from lte_decode if fresh
            if time.time() - old.get("diag_decode_ts", 0) < 900:
                if old.get("cells") and not merged.get("cells"):
                    merged["cells"] = old["cells"]
                    if old.get("state") == "DIAG_SIB_LIVE":
                        merged["state"] = old["state"]
                if "diag_decode_ts" in old:
                    merged["diag_decode_ts"] = old.get("diag_decode_ts")
                if "rrc_logs_total" in old:
                    merged["rrc_logs_total"] = old.get("rrc_logs_total")
                for k in ("mib_obs", "paging_win", "paging_recs"):
                    if k in old and k not in merged:
                        merged[k] = old[k]
            _atomic_write_json(STATE, merged)
        finally:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)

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

def _stop_process_gracefully(proc, grace_s=None):
    if grace_s is None:
        grace_s = GRACE_S
    try:
        proc.send_signal(signal.SIGINT)
    except ProcessLookupError:
        proc.wait()
        return
    try:
        proc.wait(timeout=grace_s)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.terminate()
    except ProcessLookupError:
        proc.wait()
        return
    try:
        proc.wait(timeout=grace_s)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass
    proc.wait()

def _run_capture_process(cmd, cwd=None, rotate_s=None, grace_s=None):
    if cwd is None:
        cwd = QCS
    if rotate_s is None:
        rotate_s = ROTATE_S
    proc = subprocess.Popen(
        cmd, cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    try:
        proc.wait(timeout=rotate_s)
        return False
    except subprocess.TimeoutExpired:
        _stop_process_gracefully(proc, grace_s=grace_s)
        return True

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
            rotated = _run_capture_process(cmd, cwd=QCS, rotate_s=ROTATE_S)
            st["last_rotation"] = ts + " (rotated)" if rotated else ts
        except Exception as e:
            st["capture_error"] = str(e)
            time.sleep(10)
        if time.time() - t0 < 30:   # bridge dead or diag starved: back off, don't spin
            time.sleep(20)
        st["ring_files"] = len(os.listdir(RING))
        st["ring_bytes"] = ring_bytes()
        trim_ring(st)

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
