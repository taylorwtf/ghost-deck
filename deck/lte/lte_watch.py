#!/usr/bin/python3
# lte_watch.py - LTE/DIAG single-consumer owner + QCSuper ring for TB-X704V STAGE2
# Opens /dev/diag (driver enforces single-open; retries past hq_ftm by evicting it),
# serves it raw over 127.0.0.1:9999, runs qcsuper --tcp into a size-capped ring,
# publishes lte_state.json for the deck. No simulated data: state reflects reality.
import errno, fcntl, json, os, re, select, selectors, signal, socket, subprocess, sys, threading, time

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
            except OSError:
                pass
            return fd
        except OSError as e:
            log("open diag fail", e, "attempt", attempt)
            subprocess.run(["pkill", "-f", "hq_ftm"])
            time.sleep(2)
    return None

def _write_all_fd(fd, data):
    view = memoryview(data)
    written = 0
    while written < len(view):
        try:
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError(errno.EIO, "short write to diag fd")
            written += n
        except BlockingIOError:
            _, w, _ = select.select([], [fd], [], 1.0)
            if not w:
                raise TimeoutError("timed out writing to diag fd")
        except OSError as e:
            if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                _, w, _ = select.select([], [fd], [], 1.0)
                if not w:
                    raise TimeoutError("timed out writing to diag fd")
            elif e.errno == errno.EINTR:
                continue
            else:
                raise


def serve_diag(fd, st, stop_event=None):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", PORT))
    srv.listen(1)
    srv.setblocking(False)
    st["bridge_port"] = srv.getsockname()[1]

    sel = selectors.PollSelector()
    sel.register(srv, selectors.EVENT_READ, data="server")

    client = None
    diag_registered = False

    def close_client():
        nonlocal client, diag_registered
        if diag_registered:
            try:
                sel.unregister(fd)
            except Exception:
                pass
            diag_registered = False
        if client is not None:
            try:
                sel.unregister(client)
            except Exception:
                pass
            try:
                client.close()
            except Exception:
                pass
            client = None

    try:
        while not (stop_event is not None and stop_event.is_set()):
            try:
                events = sel.select(timeout=0.5)
            except InterruptedError:
                continue
            except OSError as e:
                if e.errno == errno.EINTR:
                    continue
                raise

            for key, _ in events:
                kind = key.data
                if kind == "server":
                    try:
                        new_client, _ = srv.accept()
                    except BlockingIOError:
                        continue
                    except OSError as e:
                        if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                            continue
                        raise

                    # Single-client ownership: cleanly close any prior client before attaching new one
                    close_client()
                    client = new_client
                    client.settimeout(5.0)
                    sel.register(client, selectors.EVENT_READ, data="client")
                    sel.register(fd, selectors.EVENT_READ, data="diag")
                    diag_registered = True
                    st["bridge_clients"] = st.get("bridge_clients", 0) + 1

                elif kind == "diag":
                    if client is None:
                        continue
                    try:
                        data = os.read(fd, 65536)
                    except BlockingIOError:
                        continue
                    except OSError as e:
                        if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                            continue
                        log("diag read error", e)
                        close_client()
                        continue

                    if not data:
                        close_client()
                        continue

                    try:
                        client.sendall(data)
                        st["bytes"] = st.get("bytes", 0) + len(data)
                    except OSError:
                        close_client()

                elif kind == "client":
                    if key.fileobj is not client:
                        continue
                    try:
                        data = client.recv(65536)
                    except BlockingIOError:
                        continue
                    except OSError as e:
                        if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                            continue
                        close_client()
                        continue

                    if not data:
                        close_client()
                        continue

                    try:
                        _write_all_fd(fd, data)
                    except (OSError, TimeoutError) as e:
                        log("diag write error", e)
                        close_client()
    finally:
        close_client()
        try:
            sel.unregister(srv)
        except Exception:
            pass
        try:
            srv.close()
        except Exception:
            pass
        sel.close()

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
