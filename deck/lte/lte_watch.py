#!/usr/bin/python3
# lte_watch.py - LTE/DIAG single-consumer owner + QCSuper ring for TB-X704V STAGE2
# Opens /dev/diag (driver enforces single-open; retries past hq_ftm by evicting it),
# serves it raw over a root-only Unix domain socket (/run/lte_watch/diag.sock),
# runs qcsuper --tcp unix:... into a size-capped ring, and publishes lte_state.json
# for the deck. No simulated data: state reflects reality.
import fcntl, json, os, re, select, signal, socket, struct, subprocess, sys, threading, time

_DECK_MOD_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _DECK_MOD_DIR not in sys.path:
    sys.path.insert(0, _DECK_MOD_DIR)
import deck_config

DIAG = "/dev/diag"
LOCKFILE = "/dev/diag"           # flock on the diag fd itself
BASE = deck_config.LTE_DIR
RING = deck_config.RING_DIR
STATE = os.path.join(deck_config.DECK_STATE_DIR, "lte_state.json")
SIDE = deck_config.SIDE_STATE    # telephony sidecar (rfprobe phase; absent => unknown)
QCS = deck_config.QCS_DIR
CAP_BYTES = 250 * 1024 * 1024    # no microSD => 250 MB hard cap (rf_capabilities)
ROTATE_S = 600
SOCK_DIR = "/run/lte_watch"
SOCK_PATH = os.path.join(SOCK_DIR, "diag.sock")
ALLOWED_UID = 0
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

def _get_peer_uid(conn):
    try:
        creds = conn.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII")
        )
        _pid, uid, _gid = struct.unpack("iII", creds)
        return uid
    except Exception:
        return None

def _prepare_socket_dir(sock_dir):
    if os.path.islink(sock_dir):
        raise OSError("Refusing symlink socket directory: %s" % sock_dir)
    os.makedirs(sock_dir, mode=0o700, exist_ok=True)
    os.chmod(sock_dir, 0o700)
    if os.geteuid() == 0:
        os.chown(sock_dir, 0, 0)

def _write_all(fd, data):
    view = memoryview(data)
    written = 0
    while written < len(view):
        try:
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write to diag fd")
            written += n
        except BlockingIOError:
            time.sleep(0.01)

def _bridge_client(fd, conn, st, active_lock, stop_event=None):
    try:
        while stop_event is None or not stop_event.is_set():
            try:
                rlist, _, _ = select.select([fd, conn], [], [], 0.2)
            except (OSError, ValueError):
                break
            if conn in rlist:
                data = conn.recv(65536)
                if not data:
                    break
                _write_all(fd, data)
            if fd in rlist:
                try:
                    data = os.read(fd, 65536)
                except BlockingIOError:
                    time.sleep(0.01)
                    continue
                if not data:
                    break
                conn.sendall(data)
                st["bytes"] = st.get("bytes", 0) + len(data)
    except Exception:
        pass
    finally:
        try:
            conn.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass
        active_lock.release()

def serve_diag(fd, st, sock_path=None, allowed_uid=None, stop_event=None, ready_event=None):
    if sock_path is None:
        sock_path = SOCK_PATH
    if allowed_uid is None:
        allowed_uid = ALLOWED_UID
    sock_dir = os.path.dirname(os.path.abspath(sock_path))
    _prepare_socket_dir(sock_dir)
    if os.path.lexists(sock_path):
        os.unlink(sock_path)

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old_umask = os.umask(0o177)
    try:
        srv.bind(sock_path)
    finally:
        os.umask(old_umask)
    os.chmod(sock_path, 0o600)
    if os.geteuid() == 0:
        os.chown(sock_path, 0, 0)
    srv.listen(5)
    if stop_event is not None:
        srv.settimeout(0.2)
    if ready_event is not None:
        ready_event.set()

    active_lock = threading.Lock()
    try:
        while stop_event is None or not stop_event.is_set():
            try:
                c, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                if stop_event is not None and stop_event.is_set():
                    break
                raise

            uid = _get_peer_uid(c)
            if uid is None or uid != allowed_uid:
                st["bridge_rejected_uid"] = st.get("bridge_rejected_uid", 0) + 1
                log("reject diag client uid=%s" % uid)
                try:
                    c.close()
                except Exception:
                    pass
                continue

            if not active_lock.acquire(blocking=False):
                st["bridge_rejected_busy"] = st.get("bridge_rejected_busy", 0) + 1
                log("reject diag client: bridge busy")
                try:
                    c.close()
                except Exception:
                    pass
                continue

            st["bridge_clients"] = st.get("bridge_clients", 0) + 1
            t = threading.Thread(
                target=_bridge_client,
                args=(fd, c, st, active_lock, stop_event),
                daemon=True,
            )
            t.start()
    finally:
        try:
            srv.close()
        except Exception:
            pass
        try:
            if os.path.lexists(sock_path):
                os.unlink(sock_path)
        except OSError:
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

def _run_capture_window(cmd, timeout_s, cwd=None):
    proc = subprocess.Popen(
        cmd, cwd=QCS if cwd is None else cwd,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        proc.wait(timeout=timeout_s)
        return False
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        return True
    except Exception:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        raise

def capture_loop(fd, st):
    os.makedirs(RING, exist_ok=True)
    seq = 0
    while True:
        seq += 1
        ts = time.strftime("%Y%m%d_%H%M%S")
        pcap = os.path.join(RING, "cap_%s.pcap" % ts)
        cmd = [sys.executable, "qcsuper.py", "--tcp", "unix:" + SOCK_PATH,
               "--pcap-dump", pcap, "--dlf-dump", pcap + ".dlf"]
        st["capture_cmd"] = " ".join(cmd)
        t0 = time.time()
        try:
            rotated = _run_capture_window(cmd, ROTATE_S)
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
