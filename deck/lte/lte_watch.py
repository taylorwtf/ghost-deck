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
POLL_TIMEOUT_S = 0.25
OPEN_ATTEMPTS = 39
OPEN_RETRY_S = 2.0
CAPTURE_POLL_S = 0.5
TRIM_INTERVAL_S = 10.0
TERM_GRACE_S = 5.0
BRIDGE_READY_TIMEOUT_S = 10.0
MIN_RUN_S = 30.0
BACKOFF_S = 20.0
STATE_INTERVAL_S = 10.0
log = lambda *a: print("[lte_watch]", *a, flush=True)

_state_lock = threading.Lock()
_shutdown_event = threading.Event()
_proc_lock = threading.Lock()
_active_proc = None

def _is_eagain(exc):
    return isinstance(exc, BlockingIOError) or (
        isinstance(exc, OSError) and exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR)
    )

def sim_state():
    try:
        with open(SIDE) as f:
            d = json.load(f)
        return d.get("sim", "UNKNOWN")
    except Exception:
        return "ABSENT"          # verified by audit 2026-11-27 (gsm.sim.state=ABSENT); re-arms when sidecar appears

def write_state(st):
    # work on a shallow copy so callers' shared state dict is never mutated unsafely
    snap = dict(st)
    # preserve diag-decoded fields from lte_decode if fresh
    try:
        with open(STATE) as f:
            old = json.load(f)
        if time.time() - old.get("diag_decode_ts", 0) < 900:
            if old.get("cells") and not snap.get("cells"):
                snap["cells"] = old["cells"]
                if old.get("state") == "DIAG_SIB_LIVE":
                    snap["state"] = old["state"]
            snap["diag_decode_ts"] = old.get("diag_decode_ts")
            snap["rrc_logs_total"] = old.get("rrc_logs_total")
    except Exception:
        pass
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(snap, f)
    os.replace(tmp, STATE)

def _evict_hq_ftm():
    try:
        subprocess.run(["pkill", "-f", "hq_ftm"])
    except OSError:
        pass

def open_diag(stop_event=None):
    ev = stop_event if stop_event is not None else _shutdown_event
    for attempt in range(1, OPEN_ATTEMPTS + 1):
        if ev.is_set():
            return None
        fd = None
        try:
            fd = os.open(DIAG, os.O_RDWR | os.O_NONBLOCK)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as e:
                log("lock diag fail", e, "attempt", attempt)
                try:
                    os.close(fd)
                except OSError:
                    pass
                fd = None
                _evict_hq_ftm()
                if ev.wait(OPEN_RETRY_S):
                    return None
                continue
            return fd
        except OSError as e:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            log("open diag fail", e, "attempt", attempt)
            _evict_hq_ftm()
            if ev.wait(OPEN_RETRY_S):
                return None
    return None

def _should_stop(stop_event, global_stop):
    return (stop_event is not None and stop_event.is_set()) or (
        global_stop is not None and global_stop.is_set()
    )

def pump(src, dst, st, st_lock=None, stop_event=None, global_stop=None):
    lock = st_lock if st_lock is not None else _state_lock
    try:
        while not _should_stop(stop_event, global_stop):
            try:
                rlist, _, _ = select.select([src], [], [], POLL_TIMEOUT_S)
            except OSError as e:
                if e.errno == errno.EINTR:
                    continue
                break
            if not rlist:
                continue
            try:
                data = os.read(src, 65536)
            except OSError as e:
                if _is_eagain(e):
                    continue
                break
            if not data:
                break
            dst.sendall(data)
            with lock:
                st["bytes"] = st.get("bytes", 0) + len(data)
    except Exception:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except Exception:
            pass

def pump2(sock, fd, st, st_lock=None, stop_event=None, global_stop=None):
    try:
        while not _should_stop(stop_event, global_stop):
            try:
                rlist, _, _ = select.select([sock], [], [], POLL_TIMEOUT_S)
            except OSError as e:
                if e.errno == errno.EINTR:
                    continue
                break
            if not rlist:
                continue
            try:
                data = sock.recv(65536)
            except OSError as e:
                if _is_eagain(e):
                    continue
                break
            if not data:
                break
            view = memoryview(data)
            written = 0
            while written < len(view) and not _should_stop(stop_event, global_stop):
                try:
                    _, wlist, _ = select.select([], [fd], [], POLL_TIMEOUT_S)
                except OSError as e:
                    if e.errno == errno.EINTR:
                        continue
                    return
                if not wlist:
                    continue
                try:
                    n = os.write(fd, view[written:])
                except OSError as e:
                    if _is_eagain(e):
                        continue
                    return
                if n <= 0:
                    return
                written += n
    except Exception:
        pass

def serve_diag(fd, st, st_lock=None, ready_event=None, err_slot=None, stop_event=None, port=None):
    lock = st_lock if st_lock is not None else _state_lock
    ev = stop_event if stop_event is not None else _shutdown_event
    bind_port = PORT if port is None else port
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind(("127.0.0.1", bind_port))
        srv.listen(1)
    except OSError as e:
        log("bridge bind/listen fail", e)
        if err_slot is not None:
            if isinstance(err_slot, dict):
                err_slot["error"] = e
            elif isinstance(err_slot, list):
                err_slot.append(e)
        try:
            srv.close()
        except OSError:
            pass
        if ready_event is not None:
            ready_event.set()
        return

    if isinstance(err_slot, dict):
        err_slot["port"] = srv.getsockname()[1]
    srv.settimeout(POLL_TIMEOUT_S)
    if ready_event is not None:
        ready_event.set()

    client_lock = threading.Lock()
    try:
        while not ev.is_set():
            try:
                c, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError as e:
                if ev.is_set():
                    break
                log("bridge accept fail", e)
                if ev.wait(0.2):
                    break
                continue

            with client_lock:
                with lock:
                    st["bridge_clients"] = st.get("bridge_clients", 0) + 1
                client_stop = threading.Event()

                def _run_pump(sock=c, done=client_stop):
                    try:
                        pump(fd, sock, st, st_lock=lock, stop_event=done, global_stop=ev)
                    finally:
                        done.set()

                def _run_pump2(sock=c, done=client_stop):
                    try:
                        pump2(sock, fd, st, st_lock=lock, stop_event=done, global_stop=ev)
                    finally:
                        done.set()

                t1 = threading.Thread(target=_run_pump, daemon=True)
                t2 = threading.Thread(target=_run_pump2, daemon=True)
                try:
                    t1.start()
                    t2.start()
                    while t1.is_alive() or t2.is_alive():
                        if ev.is_set():
                            client_stop.set()
                        t1.join(timeout=POLL_TIMEOUT_S)
                        t2.join(timeout=POLL_TIMEOUT_S)
                finally:
                    client_stop.set()
                    try:
                        c.close()
                    except OSError:
                        pass
    finally:
        try:
            srv.close()
        except OSError:
            pass

def ring_bytes():
    tot = 0
    try:
        names = sorted(os.listdir(RING))
    except OSError as e:
        log("ring_bytes listdir fail", e)
        return 0
    for f in names:
        try:
            tot += os.path.getsize(os.path.join(RING, f))
        except OSError:
            pass
    return tot

def trim_ring(st, st_lock=None, active_files=None):
    lock = st_lock if st_lock is not None else _state_lock
    active = set(active_files) if active_files else set()
    failed = set()
    while ring_bytes() > CAP_BYTES:
        try:
            files = sorted(os.listdir(RING))
        except OSError as e:
            log("trim_ring listdir fail", e)
            break
        candidates = [f for f in files if f not in active and f not in failed]
        if not candidates:
            break
        target = candidates[0]
        try:
            os.unlink(os.path.join(RING, target))
            with lock:
                st["ring_trimmed"] = st.get("ring_trimmed", 0) + 1
        except OSError as e:
            log("trim_ring unlink fail", target, e)
            failed.add(target)

def terminate_child(proc, grace_s=TERM_GRACE_S):
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=grace_s)
        return
    except subprocess.TimeoutExpired:
        pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            return
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass

def _handle_signal(signum, frame):
    _shutdown_event.set()
    proc = _active_proc
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass

def install_signal_handlers():
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

def _update_ring_stats(st, lock):
    try:
        count = len(os.listdir(RING))
    except OSError:
        count = 0
    total = ring_bytes()
    with lock:
        st["ring_files"] = count
        st["ring_bytes"] = total

def capture_loop(fd, st, st_lock=None, stop_event=None):
    global _active_proc
    lock = st_lock if st_lock is not None else _state_lock
    ev = stop_event if stop_event is not None else _shutdown_event
    os.makedirs(RING, exist_ok=True)
    seq = 0
    while not ev.is_set():
        seq += 1
        ts = time.strftime("%Y%m%d_%H%M%S")
        pcap = os.path.join(RING, "cap_%s.pcap" % ts)
        dlf = pcap + ".dlf"
        active_files = {os.path.basename(pcap), os.path.basename(dlf)}
        cmd = [sys.executable, "qcsuper.py", "--tcp", "127.0.0.1:%d" % PORT,
               "--pcap-dump", pcap, "--dlf-dump", dlf]
        with lock:
            st["capture_cmd"] = " ".join(cmd)
        t0 = time.time()
        t0_mono = time.monotonic()
        last_trim = t0_mono
        rotated = False
        proc = None
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=QCS,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            with _proc_lock:
                _active_proc = proc

            while proc.poll() is None:
                if ev.is_set():
                    terminate_child(proc)
                    break
                now_mono = time.monotonic()
                if now_mono - t0_mono >= ROTATE_S:
                    terminate_child(proc)
                    rotated = True
                    break
                if now_mono - last_trim >= TRIM_INTERVAL_S:
                    trim_ring(st, st_lock=lock, active_files=active_files)
                    _update_ring_stats(st, lock)
                    last_trim = now_mono
                try:
                    proc.wait(timeout=CAPTURE_POLL_S)
                except subprocess.TimeoutExpired:
                    pass

            if not ev.is_set():
                with lock:
                    st["last_rotation"] = ts + " (rotated)" if rotated else ts
        except Exception as e:
            with lock:
                st["capture_error"] = str(e)
            if ev.wait(10):
                break
        finally:
            if proc is not None and proc.poll() is None:
                terminate_child(proc)
            with _proc_lock:
                if _active_proc is proc:
                    _active_proc = None

        if ev.is_set():
            break
        if not rotated and (time.time() - t0 < MIN_RUN_S):   # bridge dead or diag starved: back off, don't spin
            if ev.wait(BACKOFF_S):
                break
        trim_ring(st, st_lock=lock)
        _update_ring_stats(st, lock)

def write_state_loop(st, st_lock=None, stop_event=None):
    lock = st_lock if st_lock is not None else _state_lock
    ev = stop_event if stop_event is not None else _shutdown_event
    while not ev.is_set():
        sim = sim_state()
        status = "CAPTURE_STANDBY_NO_SIM" if sim != "READY" else "CAPTURE_ARMED"
        ts = time.strftime("%FT%T%z")
        with lock:
            st["sim"] = sim
            st["status"] = status
            st["ts"] = ts
            snap = dict(st)
        try:
            write_state(snap)
        except OSError as e:
            log("write_state fail", e)
        if ev.wait(STATE_INTERVAL_S):
            break

def main():
    _shutdown_event.clear()
    install_signal_handlers()
    os.makedirs(RING, exist_ok=True)
    st = {"started": time.strftime("%FT%T%z"), "status": "INIT", "bytes": 0,
          "sim": sim_state(), "diag_open": False}
    with _state_lock:
        snap = dict(st)
    write_state(snap)
    fd = open_diag(stop_event=_shutdown_event)
    if fd is None:
        with _state_lock:
            st["status"] = "DIAG_UNAVAILABLE"
            snap = dict(st)
        write_state(snap)
        sys.exit(1)

    with _state_lock:
        st["diag_open"] = True
        st["sim"] = sim_state()
        st["status"] = "CAPTURE_STANDBY_NO_SIM" if st["sim"] != "READY" else "CAPTURE_ARMED"
        st["note"] = "modem up, no SIM => no serving cell; DIAG logging active, ring recording; re-arm on sidecar sim=READY"

    ready_event = threading.Event()
    bridge_err = []
    bridge_thread = threading.Thread(
        target=serve_diag,
        args=(fd, st, _state_lock, ready_event, bridge_err, _shutdown_event),
        daemon=True,
    )
    bridge_thread.start()
    if not ready_event.wait(timeout=BRIDGE_READY_TIMEOUT_S) or bridge_err:
        err_msg = str(bridge_err[0]) if bridge_err else "bridge startup timeout"
        log("bridge startup failed:", err_msg)
        with _state_lock:
            st["status"] = "BRIDGE_UNAVAILABLE"
            st["bridge_error"] = err_msg
            snap = dict(st)
        try:
            write_state(snap)
        except OSError:
            pass
        _shutdown_event.set()
        try:
            os.close(fd)
        except OSError:
            pass
        sys.exit(1)

    state_thread = threading.Thread(
        target=write_state_loop,
        args=(st, _state_lock, _shutdown_event),
        daemon=True,
    )
    state_thread.start()
    try:
        capture_loop(fd, st, st_lock=_state_lock, stop_event=_shutdown_event)
    finally:
        _shutdown_event.set()
        bridge_thread.join(timeout=2.0)
        state_thread.join(timeout=2.0)
        try:
            os.close(fd)
        except OSError:
            pass

if __name__ == "__main__":
    main()
