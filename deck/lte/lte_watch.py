#!/usr/bin/python3
# lte_watch.py - LTE/DIAG single-consumer owner + QCSuper ring for TB-X704V STAGE2
# Opens /dev/diag (driver enforces single-open; retries past hq_ftm by evicting it),
# serves it over a root-only Unix domain socket (/run/lte_watch/diag.sock) with
# an opt-in read-only root-only Unix fanout tap (/run/lte_watch/diag_tap.sock),
# runs qcsuper --tcp unix:... into a size-capped ring, and publishes lte_state.json
# for the deck. No simulated data: state reflects reality.
import collections, fcntl, json, os, queue, re, select, signal, socket, struct, subprocess, sys, threading, time

DIAG = "/dev/diag"
LOCKFILE = "/dev/diag"           # flock on the diag fd itself
BASE = "/root/deck/lte"
RING = BASE + "/ring"
STATE = "/data/adb/edge-core/lte_state.json"
SIDE = "/data/local/tmp/rf_state.json"   # telephony sidecar (rfprobe phase; absent => unknown)
QCS = "/root/deck/lte/qcsuper"
CAP_BYTES = 250 * 1024 * 1024    # no microSD => 250 MB hard cap (rf_capabilities)
ROTATE_S = 600
SOCK_DIR = "/run/lte_watch"
SOCK_PATH = os.path.join(SOCK_DIR, "diag.sock")
TAP_SOCK_PATH = os.path.join(SOCK_DIR, "diag_tap.sock")
ALLOWED_UID = 0
TAP_ENABLE_ENV = "LTE_DIAG_TAP"
TAP_SOCK_ENV = "LTE_DIAG_TAP_SOCK"
TAP_QUEUE_MAX_ENV = "LTE_DIAG_TAP_QUEUE_MAX"
DEFAULT_TAP_QUEUE_MAX = 256
MEMORY_DEVICE_MODE_ENV = "LTE_DIAG_MEMORY_DEVICE_MODE"

# Qualcomm /dev/diag ioctl and framing constants (matches vendored adb_bridge.c)
DIAG_IOCTL_SWITCH_LOGGING = 7
MEMORY_DEVICE_MODE = 2
DIAG_CON_ALL = 0x001F  # APSS | MPSS | LPASS | WCNSS | SENSORS
USER_SPACE_DATA_TYPE = 0x00000020
USER_SPACE_DATA_HDR = struct.pack("<I", USER_SPACE_DATA_TYPE)
_TRUTHY = frozenset(("1", "true", "yes", "on"))
_FALSY = frozenset(("0", "false", "no", "off"))
log = lambda *a: print("[lte_watch]", *a, flush=True)

def parse_tap_sock(val=None, enable_val=None):
    raw = os.environ.get(TAP_SOCK_ENV, "") if val is None else str(val)
    raw = raw.strip()
    if raw:
        low = raw.lower()
        if low in _FALSY:
            return None
        if low in _TRUTHY:
            return TAP_SOCK_PATH
        if not raw.startswith("/") or "\x00" in raw:
            log("ignoring invalid %s=%r" % (TAP_SOCK_ENV, raw))
            return None
        return raw
    en = os.environ.get(TAP_ENABLE_ENV, "") if enable_val is None else str(enable_val)
    if en.strip().lower() in _TRUTHY:
        return TAP_SOCK_PATH
    return None

def parse_memory_device_mode(val=None):
    raw = os.environ.get(MEMORY_DEVICE_MODE_ENV, "") if val is None else str(val)
    return raw.strip().lower() in _TRUTHY

def enable_memory_device_mode(fd, ioctl_fn=None):
    """Switch /dev/diag to MEMORY_DEVICE_MODE via DIAG_IOCTL_SWITCH_LOGGING.
    Tries Android 7.x diag_logging_mode_param_t (<IIB), then Android 6.0 (<I),
    then legacy int arg. Returns (ok, error_str_or_None).
    """
    fn = fcntl.ioctl if ioctl_fn is None else ioctl_fn
    attempts = (
        bytearray(struct.pack("<IIB", MEMORY_DEVICE_MODE, DIAG_CON_ALL, 0)),
        bytearray(struct.pack("<I", MEMORY_DEVICE_MODE)),
        MEMORY_DEVICE_MODE,
    )
    last_err = None
    for arg in attempts:
        try:
            fn(fd, DIAG_IOCTL_SWITCH_LOGGING, arg)
            return True, None
        except OSError as e:
            last_err = str(e)
    return False, last_err

def unwrap_user_space_containers(chunk):
    """Unwrap one or more [0x20][nb_msgs]{[msg_len][hdlc_frame]...} containers.
    Returns (unwrapped_bytes, container_count) if chunk consists strictly of
    valid USER_SPACE_DATA_TYPE containers, or (None, 0) for non-container data.
    """
    n = len(chunk)
    if n < 12:
        return None, 0
    off = 0
    out = []
    containers = 0
    while off < n:
        if off + 8 > n:
            return None, 0
        dtype, nb_msgs = struct.unpack_from("<II", chunk, off)
        if dtype != USER_SPACE_DATA_TYPE or nb_msgs == 0 or nb_msgs > 4096:
            return None, 0
        off += 8
        for _ in range(nb_msgs):
            if off + 4 > n:
                return None, 0
            msg_len = struct.unpack_from("<I", chunk, off)[0]
            off += 4
            if msg_len == 0 or off + msg_len > n:
                return None, 0
            out.append(chunk[off : off + msg_len])
            off += msg_len
        containers += 1
    return b"".join(out), containers

def parse_tap_queue_max(val=None):
    raw = os.environ.get(TAP_QUEUE_MAX_ENV, "") if val is None else str(val)
    raw = raw.strip()
    if not raw:
        return DEFAULT_TAP_QUEUE_MAX
    try:
        n = int(raw, 10)
    except ValueError:
        return DEFAULT_TAP_QUEUE_MAX
    return max(1, n)

def sim_state():
    try:
        d = json.load(open(SIDE))
        return d.get("sim", "UNKNOWN")
    except Exception:
        return "ABSENT"          # verified by audit 2026-11-27 (gsm.sim.state=ABSENT); re-arms when sidecar appears

def write_state(st):
    snap = dict(st)
    # preserve diag-decoded fields from lte_decode if fresh
    try:
        old = json.load(open(STATE))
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

def _close_sock(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass
    try:
        sock.close()
    except Exception:
        pass

class _TapSubscriber:
    """Bounded non-blocking read-only fanout subscriber."""

    def __init__(self, sock, maxlen, on_close, on_write_reject):
        self.sock = sock
        self.maxlen = max(1, int(maxlen))
        self.buf = collections.deque()
        self.cond = threading.Condition()
        self.closed = False
        self.dropped = 0
        self._on_close = on_close
        self._on_write_reject = on_write_reject

    def enqueue(self, data):
        dropped = False
        with self.cond:
            if self.closed:
                return False
            if len(self.buf) >= self.maxlen:
                self.buf.popleft()
                self.dropped += 1
                dropped = True
            self.buf.append(data)
            self.cond.notify()
        return dropped

    def close(self):
        with self.cond:
            if self.closed:
                return
            self.closed = True
            self.buf.clear()
            self.cond.notify_all()
        _close_sock(self.sock)
        self._on_close(self)

    def start(self):
        threading.Thread(target=self._writer_loop, daemon=True).start()
        threading.Thread(target=self._read_guard_loop, daemon=True).start()

    def _writer_loop(self):
        try:
            while True:
                with self.cond:
                    while not self.buf and not self.closed:
                        self.cond.wait(timeout=0.5)
                    if self.closed:
                        break
                    chunk = self.buf.popleft()
                self.sock.sendall(chunk)
        except Exception:
            pass
        finally:
            self.close()

    def _read_guard_loop(self):
        """Enforce read-only contract: close any tap client that sends bytes."""
        try:
            while not self.closed:
                data = self.sock.recv(4096)
                if not data:
                    break
                self._on_write_reject()
                log("read-only tap client attempted write (%d B); closing" % len(data))
                break
        except Exception:
            pass
        finally:
            self.close()

class DiagBridge:
    """Single /dev/diag reader with root-only Unix control socket and opt-in read-only fanout."""

    def __init__(
        self,
        fd,
        st,
        sock_path=None,
        allowed_uid=None,
        tap_sock_path=None,
        tap_queue_max=None,
        memory_device_mode=False,
        ioctl_fn=None,
    ):
        self.fd = fd
        self.st = st
        self.sock_path = SOCK_PATH if sock_path is None else sock_path
        self.allowed_uid = ALLOWED_UID if allowed_uid is None else allowed_uid
        self.tap_sock_path = tap_sock_path
        self.tap_queue_max = parse_tap_queue_max(tap_queue_max)
        self.memory_device_mode = bool(memory_device_mode)
        self.memory_device_active = False
        self._ioctl_fn = ioctl_fn
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._consumer_cond = threading.Condition(self._lock)
        self._diag_write_lock = threading.Lock()
        self._ctrl_sock = None
        self._ctrl_queue = None
        self._tap_subs = []
        self._ctrl_srv = None
        self._tap_srv = None
        self._threads = []

        self.st.setdefault("bytes", 0)
        self.st.setdefault("bridge_clients", 0)
        self.st.setdefault("control_rejected", 0)
        self.st.setdefault("bridge_rejected_busy", 0)
        self.st.setdefault("bridge_rejected_uid", 0)
        self.st["tap_sock"] = None
        self.st.setdefault("tap_clients", 0)
        self.st.setdefault("tap_dropped", 0)
        self.st.setdefault("tap_write_rejected", 0)
        self.st.setdefault("tap_rejected_uid", 0)
        self.st["memory_device_mode"] = False
        self.st.setdefault("diag_containers_unwrapped", 0)

    def start(self):
        if self.memory_device_mode:
            ok, err = enable_memory_device_mode(self.fd, ioctl_fn=self._ioctl_fn)
            self.memory_device_active = ok
            self.st["memory_device_mode"] = ok
            if ok:
                log("enabled MEMORY_DEVICE_MODE on /dev/diag")
            else:
                self.st["memory_device_mode_error"] = err
                log("MEMORY_DEVICE_MODE ioctl failed: %s" % err)

        sock_dir = os.path.dirname(os.path.abspath(self.sock_path))
        _prepare_socket_dir(sock_dir)
        if os.path.lexists(self.sock_path):
            os.unlink(self.sock_path)

        self._ctrl_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old_umask = os.umask(0o177)
        try:
            self._ctrl_srv.bind(self.sock_path)
        finally:
            os.umask(old_umask)
        os.chmod(self.sock_path, 0o600)
        if os.geteuid() == 0:
            os.chown(self.sock_path, 0, 0)
        self._ctrl_srv.listen(5)
        self._ctrl_srv.settimeout(0.2)

        if self.tap_sock_path is not None:
            if os.path.abspath(self.tap_sock_path) == os.path.abspath(self.sock_path):
                raise ValueError("tap_sock_path must differ from control sock_path")
            tap_dir = os.path.dirname(os.path.abspath(self.tap_sock_path))
            _prepare_socket_dir(tap_dir)
            if os.path.lexists(self.tap_sock_path):
                os.unlink(self.tap_sock_path)

            self._tap_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            old_umask = os.umask(0o177)
            try:
                self._tap_srv.bind(self.tap_sock_path)
            finally:
                os.umask(old_umask)
            os.chmod(self.tap_sock_path, 0o600)
            if os.geteuid() == 0:
                os.chown(self.tap_sock_path, 0, 0)
            self._tap_srv.listen(8)
            self._tap_srv.settimeout(0.2)
            self.st["tap_sock"] = self.tap_sock_path
            log("read-only DIAG tap listening on %s (queue=%d)"
                % (self.tap_sock_path, self.tap_queue_max))

        targets = [self._diag_reader_loop, self._ctrl_accept_loop]
        if self._tap_srv is not None:
            targets.append(self._tap_accept_loop)
        for fn in targets:
            t = threading.Thread(target=fn, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self):
        self._stop.set()
        for srv in (self._ctrl_srv, self._tap_srv):
            if srv is not None:
                try:
                    srv.close()
                except Exception:
                    pass
        with self._lock:
            ctrl_sock = self._ctrl_sock
            ctrl_q = self._ctrl_queue
            self._ctrl_sock = None
            self._ctrl_queue = None
            subs = list(self._tap_subs)
            self._consumer_cond.notify_all()
        if ctrl_q is not None:
            ctrl_q.put(None)
        if ctrl_sock is not None:
            _close_sock(ctrl_sock)
        for sub in subs:
            sub.close()
        for t in self._threads:
            t.join(timeout=2.0)
        for path in (self.sock_path, self.tap_sock_path):
            if not path:
                continue
            try:
                if os.path.lexists(path):
                    os.unlink(path)
            except OSError:
                pass

    def _write_diag(self, data):
        """Write control bytes to /dev/diag; ONLY called from the exclusive control client."""
        payload = USER_SPACE_DATA_HDR + bytes(data) if self.memory_device_active else data
        view = memoryview(payload)
        total = 0
        with self._diag_write_lock:
            while total < len(view) and not self._stop.is_set():
                try:
                    n = os.write(self.fd, view[total:])
                    if n <= 0:
                        break
                    total += n
                except BlockingIOError:
                    try:
                        select.select([], [self.fd], [], 0.2)
                    except OSError:
                        break
                except InterruptedError:
                    continue

    def _diag_reader_loop(self):
        """Dedicated single reader owning all os.read() calls on /dev/diag."""
        while not self._stop.is_set():
            with self._lock:
                while not self._stop.is_set() and self._ctrl_queue is None and not self._tap_subs:
                    self._consumer_cond.wait(timeout=0.2)
                if self._stop.is_set():
                    break
            try:
                ready, _, _ = select.select([self.fd], [], [], 0.2)
            except (OSError, ValueError):
                break
            if not ready:
                continue
            try:
                data = os.read(self.fd, 65536)
            except BlockingIOError:
                continue
            except InterruptedError:
                continue
            except OSError:
                break
            if not data:
                break

            unwrapped, containers = unwrap_user_space_containers(data)
            out_data = unwrapped if unwrapped is not None else data

            with self._lock:
                self.st["bytes"] = self.st.get("bytes", 0) + len(out_data)
                if containers:
                    self.st["diag_containers_unwrapped"] = (
                        self.st.get("diag_containers_unwrapped", 0) + containers
                    )
                ctrl_q = self._ctrl_queue
                subs = list(self._tap_subs)

            if not out_data:
                continue

            if ctrl_q is not None:
                ctrl_q.put(out_data)

            dropped_count = 0
            for sub in subs:
                if sub.enqueue(out_data):
                    dropped_count += 1
            if dropped_count:
                with self._lock:
                    self.st["tap_dropped"] = self.st.get("tap_dropped", 0) + dropped_count

    def _ctrl_accept_loop(self):
        while not self._stop.is_set():
            try:
                c, _ = self._ctrl_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break

            uid = _get_peer_uid(c)
            if uid is None or uid != self.allowed_uid:
                with self._lock:
                    self.st["bridge_rejected_uid"] = self.st.get("bridge_rejected_uid", 0) + 1
                log("reject diag client uid=%s" % uid)
                _close_sock(c)
                continue

            with self._lock:
                if self._ctrl_sock is not None:
                    self.st["bridge_rejected_busy"] = self.st.get("bridge_rejected_busy", 0) + 1
                    self.st["control_rejected"] = self.st.get("control_rejected", 0) + 1
                    busy = True
                else:
                    q = queue.Queue()
                    self._ctrl_sock = c
                    self._ctrl_queue = q
                    self.st["bridge_clients"] = self.st.get("bridge_clients", 0) + 1
                    self._consumer_cond.notify_all()
                    busy = False

            if busy:
                log("reject diag client: bridge busy")
                _close_sock(c)
                continue

            threading.Thread(target=self._ctrl_writer_loop, args=(c, q), daemon=True).start()
            threading.Thread(target=self._ctrl_reader_loop, args=(c,), daemon=True).start()

    def _clear_ctrl(self, sock):
        q = None
        with self._lock:
            if self._ctrl_sock is sock:
                q = self._ctrl_queue
                self._ctrl_sock = None
                self._ctrl_queue = None
        if q is not None:
            q.put(None)
        _close_sock(sock)

    def _ctrl_writer_loop(self, sock, q):
        try:
            while not self._stop.is_set():
                try:
                    chunk = q.get(timeout=0.5)
                except queue.Empty:
                    continue
                if chunk is None:
                    break
                sock.sendall(chunk)
        except Exception:
            pass
        finally:
            self._clear_ctrl(sock)

    def _ctrl_reader_loop(self, sock):
        try:
            while not self._stop.is_set():
                data = sock.recv(65536)
                if not data:
                    break
                self._write_diag(data)
        except Exception:
            pass
        finally:
            self._clear_ctrl(sock)

    def _tap_accept_loop(self):
        while not self._stop.is_set():
            try:
                c, _ = self._tap_srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break

            uid = _get_peer_uid(c)
            if uid is None or uid != self.allowed_uid:
                with self._lock:
                    self.st["tap_rejected_uid"] = self.st.get("tap_rejected_uid", 0) + 1
                log("reject diag tap client uid=%s" % uid)
                _close_sock(c)
                continue

            sub = _TapSubscriber(
                c,
                maxlen=self.tap_queue_max,
                on_close=self._remove_tap_sub,
                on_write_reject=self._inc_tap_write_reject,
            )
            with self._lock:
                self._tap_subs.append(sub)
                self.st["tap_clients"] = len(self._tap_subs)
                self._consumer_cond.notify_all()
            sub.start()

    def _remove_tap_sub(self, sub):
        with self._lock:
            if sub in self._tap_subs:
                self._tap_subs.remove(sub)
            self.st["tap_clients"] = len(self._tap_subs)

    def _inc_tap_write_reject(self):
        with self._lock:
            self.st["tap_write_rejected"] = self.st.get("tap_write_rejected", 0) + 1

def serve_diag(
    fd,
    st,
    sock_path=None,
    allowed_uid=None,
    stop_event=None,
    ready_event=None,
    tap_sock_path=None,
    memory_device_mode=None,
):
    if tap_sock_path is None:
        tap_sock_path = parse_tap_sock()
    if memory_device_mode is None:
        memory_device_mode = parse_memory_device_mode()
    bridge = DiagBridge(
        fd,
        st,
        sock_path=sock_path,
        allowed_uid=allowed_uid,
        tap_sock_path=tap_sock_path,
        memory_device_mode=memory_device_mode,
    )
    bridge.start()
    if ready_event is not None:
        ready_event.set()
    try:
        if stop_event is not None:
            while not stop_event.is_set() and not bridge._stop.is_set():
                stop_event.wait(timeout=0.2)
        else:
            while not bridge._stop.is_set():
                time.sleep(1.0)
    finally:
        bridge.stop()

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
