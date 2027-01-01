#!/usr/bin/python3
# lte_watch.py - LTE/DIAG single-consumer owner + QCSuper ring for TB-X704V STAGE2
# Opens /dev/diag (driver enforces single-open; retries past hq_ftm by evicting it),
# serves it raw over a root-only Unix domain socket (/run/lte_watch/diag.sock) with
# an opt-in read-only loopback fanout tap (LTE_DIAG_TAP_PORT), runs qcsuper --tcp
# unix:... into a size-capped ring, and publishes lte_state.json for the deck.
# No simulated data: state reflects reality.
import collections, contextlib, fcntl, json, os, queue, re, select, signal, socket, struct, subprocess, sys, threading, time

_DECK_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)
from state_io import atomic_update_json
import trusted_io

DIAG = "/dev/diag"
LOCKFILE = "/dev/diag"           # flock on the diag fd itself
BASE = "/root/deck/lte"
RING = BASE + "/ring"
STATE = "/data/adb/edge-core/lte_state.json"
SIDE = "/data/adb/edge-core/rf_state.json"   # root-only telephony sidecar (absent => ABSENT)
QCS = "/root/deck/lte/qcsuper"
CAP_BYTES = 250 * 1024 * 1024    # no microSD => 250 MB hard cap (rf_capabilities)
ROTATE_S = 600
TRIM_INTERVAL_S = 30
SOCK_DIR = "/run/lte_watch"
SOCK_PATH = os.path.join(SOCK_DIR, "diag.sock")
ALLOWED_UID = 0
TAP_PORT_ENV = "LTE_DIAG_TAP_PORT"
TAP_QUEUE_MAX_ENV = "LTE_DIAG_TAP_QUEUE_MAX"
DEFAULT_TAP_QUEUE_MAX = 256
CTRL_QUEUE_MAX_ENV = "LTE_DIAG_CTRL_QUEUE_MAX"
DEFAULT_CTRL_QUEUE_MAX = 512
log = lambda *a: print("[lte_watch]", *a, flush=True)

def parse_tap_port(val=None):
    raw = os.environ.get(TAP_PORT_ENV, "") if val is None else str(val)
    raw = raw.strip()
    if not raw:
        return None
    try:
        p = int(raw, 10)
    except ValueError:
        log("ignoring invalid %s=%r" % (TAP_PORT_ENV, raw))
        return None
    if p <= 0 or p > 65535:
        return None
    return p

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

def parse_ctrl_queue_max(val=None):
    raw = os.environ.get(CTRL_QUEUE_MAX_ENV, "") if val is None else str(val)
    raw = raw.strip()
    if not raw:
        return DEFAULT_CTRL_QUEUE_MAX
    try:
        n = int(raw, 10)
    except ValueError:
        return DEFAULT_CTRL_QUEUE_MAX
    return max(1, n)

def sim_state():
    return trusted_io.read_sim_state(SIDE, default="ABSENT")

def _lock_ctx(state_lock):
    return state_lock if state_lock is not None else contextlib.nullcontext()

def write_state(st, state_lock=None):
    with _lock_ctx(state_lock):
        snap = dict(st)
    # preserve diag-decoded fields from lte_decode if fresh
    def _merge(old):
        merged = dict(snap)
        if isinstance(old, dict) and time.time() - old.get("diag_decode_ts", 0) < 900:
            if old.get("cells") and not merged.get("cells"):
                merged["cells"] = old["cells"]
                if old.get("state") == "DIAG_SIB_LIVE":
                    merged["state"] = old["state"]
            elif old.get("state") == "DIAG_SILENT":
                if not merged.get("state"):
                    merged["state"] = old["state"]
                if "cells" not in merged and "cells" in old:
                    merged["cells"] = old["cells"]
            for k in ("diag_decode_ts", "rrc_logs_total", "mib_obs", "paging_win"):
                if k in old:
                    merged[k] = old[k]
        return merged
    return atomic_update_json(STATE, _merge, default=dict)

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

def _enqueue_ctrl_sentinel(q):
    if q is None:
        return
    try:
        q.put_nowait(None)
    except queue.Full:
        try:
            q.get_nowait()
        except queue.Empty:
            pass
        try:
            q.put_nowait(None)
        except queue.Full:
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

    def __init__(self, fd, st, sock_path=None, allowed_uid=None, tap_port=None, tap_queue_max=None, ctrl_queue_max=None, state_lock=None):
        self.fd = fd
        self.st = st
        self._state_lock = state_lock
        self.sock_path = SOCK_PATH if sock_path is None else sock_path
        self.allowed_uid = ALLOWED_UID if allowed_uid is None else allowed_uid
        self.tap_port = tap_port
        self.tap_queue_max = parse_tap_queue_max(tap_queue_max)
        self.ctrl_queue_max = parse_ctrl_queue_max(ctrl_queue_max)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._consumer_cond = threading.Condition(self._lock)
        self._diag_write_lock = threading.Lock()
        self._ctrl_sock = None
        self._ctrl_queue = None
        self._tap_subs = []
        self._ctrl_srv = None
        self._tap_srv = None
        self._ctrl_bound = False
        self.bound_tap_port = None
        self._threads = []

        with _lock_ctx(self._state_lock):
            self.st.setdefault("bytes", 0)
            self.st.setdefault("bridge_clients", 0)
            self.st.setdefault("control_rejected", 0)
            self.st.setdefault("bridge_rejected_busy", 0)
            self.st.setdefault("bridge_rejected_uid", 0)
            self.st.setdefault("ctrl_overflow_disconnects", 0)
            self.st.setdefault("diag_error", None)
            self.st["tap_port"] = None
            self.st["tap_error"] = None
            self.st.setdefault("tap_clients", 0)
            self.st.setdefault("tap_dropped", 0)
            self.st.setdefault("tap_write_rejected", 0)

    def start(self):
        try:
            sock_dir = os.path.dirname(os.path.abspath(self.sock_path))
            _prepare_socket_dir(sock_dir)
            if os.path.lexists(self.sock_path):
                os.unlink(self.sock_path)

            self._ctrl_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._ctrl_bound = True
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

            if self.tap_port is not None:
                tap_srv = None
                try:
                    tap_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    tap_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    tap_srv.bind(("127.0.0.1", self.tap_port))
                    tap_srv.listen(8)
                    tap_srv.settimeout(0.2)
                    self._tap_srv = tap_srv
                    self.bound_tap_port = self._tap_srv.getsockname()[1]
                    with _lock_ctx(self._state_lock):
                        self.st["tap_port"] = self.bound_tap_port
                        self.st["tap_error"] = None
                    log("read-only DIAG tap listening on 127.0.0.1:%d (queue=%d)"
                        % (self.bound_tap_port, self.tap_queue_max))
                except OSError as e:
                    if tap_srv is not None:
                        _close_sock(tap_srv)
                    self._tap_srv = None
                    self.bound_tap_port = None
                    with _lock_ctx(self._state_lock):
                        self.st["tap_port"] = None
                        self.st["tap_error"] = str(e)
                    log("WARNING: failed to bind read-only DIAG tap on 127.0.0.1:%d (%s); continuing without tap"
                        % (self.tap_port, e))

            targets = [self._diag_reader_loop, self._ctrl_accept_loop]
            if self._tap_srv is not None:
                targets.append(self._tap_accept_loop)
            for fn in targets:
                t = threading.Thread(target=fn, daemon=True)
                t.start()
                self._threads.append(t)
        except BaseException:
            self.stop()
            raise

    def stop(self):
        self._stop.set()
        with self._lock:
            ctrl_srv = self._ctrl_srv
            tap_srv = self._tap_srv
            self._ctrl_srv = None
            self._tap_srv = None
            ctrl_sock = self._ctrl_sock
            ctrl_q = self._ctrl_queue
            self._ctrl_sock = None
            self._ctrl_queue = None
            subs = list(self._tap_subs)
            threads = list(self._threads)
            ctrl_bound = self._ctrl_bound
            self._consumer_cond.notify_all()
        for srv in (ctrl_srv, tap_srv):
            if srv is not None:
                try:
                    srv.close()
                except Exception:
                    pass
        if ctrl_sock is not None:
            _close_sock(ctrl_sock)
        _enqueue_ctrl_sentinel(ctrl_q)
        for sub in subs:
            sub.close()
        cur = threading.current_thread()
        for t in threads:
            if t is not cur and t.is_alive():
                t.join(timeout=2.0)
        if ctrl_bound:
            try:
                if os.path.lexists(self.sock_path):
                    os.unlink(self.sock_path)
            except OSError:
                pass

    def _write_diag(self, data):
        """Write control bytes to /dev/diag; ONLY called from the exclusive control client."""
        view = memoryview(data)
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
        fail_reason = None
        while not self._stop.is_set():
            with self._lock:
                while not self._stop.is_set() and self._ctrl_queue is None and not self._tap_subs:
                    self._consumer_cond.wait(timeout=0.2)
                if self._stop.is_set():
                    break
            try:
                ready, _, _ = select.select([self.fd], [], [], 0.2)
            except (OSError, ValueError) as e:
                fail_reason = "diag_select_error: %s" % e
                break
            if not ready:
                continue
            try:
                data = os.read(self.fd, 65536)
            except BlockingIOError:
                continue
            except InterruptedError:
                continue
            except OSError as e:
                fail_reason = "diag_read_error: %s" % e
                break
            if not data:
                fail_reason = "diag_eof"
                break

            with self._lock:
                with _lock_ctx(self._state_lock):
                    self.st["bytes"] = self.st.get("bytes", 0) + len(data)
                ctrl_q = self._ctrl_queue
                ctrl_sock = self._ctrl_sock
                subs = list(self._tap_subs)

            if ctrl_q is not None:
                try:
                    ctrl_q.put_nowait(data)
                except queue.Full:
                    with self._lock:
                        still_current = (
                            self._ctrl_sock is ctrl_sock and self._ctrl_queue is ctrl_q
                        )
                        if still_current:
                            with _lock_ctx(self._state_lock):
                                self.st["ctrl_overflow_disconnects"] = (
                                    self.st.get("ctrl_overflow_disconnects", 0) + 1
                                )
                    if still_current:
                        log("control client queue overflow (max=%d); disconnecting stalled client"
                            % self.ctrl_queue_max)
                        self._clear_ctrl(ctrl_sock)

            dropped_count = 0
            for sub in subs:
                if sub.enqueue(data):
                    dropped_count += 1
            if dropped_count:
                with self._lock:
                    with _lock_ctx(self._state_lock):
                        self.st["tap_dropped"] = self.st.get("tap_dropped", 0) + dropped_count

        if fail_reason is not None and not self._stop.is_set():
            with self._lock:
                with _lock_ctx(self._state_lock):
                    self.st["diag_open"] = False
                    self.st["diag_error"] = fail_reason
            log("diag reader failed (%s); stopping bridge" % fail_reason)
            self.stop()

    def _ctrl_accept_loop(self):
        while not self._stop.is_set():
            srv = self._ctrl_srv
            if srv is None:
                break
            try:
                c, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break

            uid = _get_peer_uid(c)
            if uid is None or uid != self.allowed_uid:
                with self._lock:
                    with _lock_ctx(self._state_lock):
                        self.st["bridge_rejected_uid"] = self.st.get("bridge_rejected_uid", 0) + 1
                log("reject diag client uid=%s" % uid)
                _close_sock(c)
                continue

            stopping = False
            with self._lock:
                if self._stop.is_set():
                    stopping = True
                    busy = False
                elif self._ctrl_sock is not None:
                    with _lock_ctx(self._state_lock):
                        self.st["bridge_rejected_busy"] = self.st.get("bridge_rejected_busy", 0) + 1
                        self.st["control_rejected"] = self.st.get("control_rejected", 0) + 1
                    busy = True
                else:
                    q = queue.Queue(maxsize=self.ctrl_queue_max)
                    self._ctrl_sock = c
                    self._ctrl_queue = q
                    with _lock_ctx(self._state_lock):
                        self.st["bridge_clients"] = self.st.get("bridge_clients", 0) + 1
                    self._consumer_cond.notify_all()
                    busy = False

            if stopping:
                _close_sock(c)
                break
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
        _close_sock(sock)
        _enqueue_ctrl_sentinel(q)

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
            srv = self._tap_srv
            if srv is None:
                break
            try:
                c, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break

            sub = _TapSubscriber(
                c,
                maxlen=self.tap_queue_max,
                on_close=self._remove_tap_sub,
                on_write_reject=self._inc_tap_write_reject,
            )
            with self._lock:
                if self._stop.is_set():
                    stopping = True
                else:
                    stopping = False
                    self._tap_subs.append(sub)
                    with _lock_ctx(self._state_lock):
                        self.st["tap_clients"] = len(self._tap_subs)
                    self._consumer_cond.notify_all()
            if stopping:
                _close_sock(c)
                break
            sub.start()

    def _remove_tap_sub(self, sub):
        with self._lock:
            if sub in self._tap_subs:
                self._tap_subs.remove(sub)
            with _lock_ctx(self._state_lock):
                self.st["tap_clients"] = len(self._tap_subs)

    def _inc_tap_write_reject(self):
        with self._lock:
            with _lock_ctx(self._state_lock):
                self.st["tap_write_rejected"] = self.st.get("tap_write_rejected", 0) + 1

def serve_diag(fd, st, sock_path=None, allowed_uid=None, stop_event=None, ready_event=None, tap_port=None, ctrl_queue_max=None, exit_event=None, state_lock=None):
    if tap_port is None:
        tap_port = parse_tap_port()
    bridge = DiagBridge(
        fd,
        st,
        sock_path=sock_path,
        allowed_uid=allowed_uid,
        tap_port=tap_port,
        ctrl_queue_max=ctrl_queue_max,
        state_lock=state_lock,
    )
    try:
        bridge.start()
        if ready_event is not None:
            ready_event.set()
        if stop_event is not None:
            while not stop_event.is_set() and not bridge._stop.is_set():
                stop_event.wait(timeout=0.2)
        else:
            while not bridge._stop.is_set():
                bridge._stop.wait(timeout=0.2)
    finally:
        try:
            bridge.stop()
        finally:
            if exit_event is not None:
                exit_event.set()

_active_capture_lock = threading.Lock()
_active_capture_pid = None


def _get_active_capture_pid():
    with _active_capture_lock:
        return _active_capture_pid


def _set_active_capture_pid(pid):
    global _active_capture_pid
    with _active_capture_lock:
        _active_capture_pid = pid


def _clear_active_capture_pid(pid):
    global _active_capture_pid
    with _active_capture_lock:
        if _active_capture_pid == pid:
            _active_capture_pid = None


def _open_ring_files(proc_pid, ring_dir=None):
    if proc_pid is None:
        return set()
    ring_path = RING if ring_dir is None else ring_dir
    if not ring_path or not os.path.isdir(ring_path):
        return set()
    ring_real = os.path.realpath(ring_path)
    prefix = ring_real + os.sep
    fd_dir = "/proc/%d/fd" % int(proc_pid)
    active = set()
    try:
        entries = os.listdir(fd_dir)
    except OSError:
        return active
    for entry in entries:
        try:
            target = os.readlink(os.path.join(fd_dir, entry))
        except OSError:
            continue
        if not target.startswith("/"):
            continue
        resolved = os.path.realpath(target)
        if resolved.startswith(prefix):
            active.add(resolved)
    return active


def ring_bytes():
    if not os.path.isdir(RING):
        return 0
    tot = 0
    for f in sorted(os.listdir(RING)):
        path = os.path.join(RING, f)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        try:
            tot += os.path.getsize(path)
        except OSError:
            pass
    return tot


def trim_ring(st, state_lock=None, exclude_paths=None, proc_pid=None):
    if not os.path.isdir(RING):
        return 0
    removed = 0
    while ring_bytes() > CAP_BYTES:
        protected = set()
        if exclude_paths is not None:
            for p in exclude_paths:
                if p:
                    protected.add(os.path.realpath(p))
        if proc_pid is not None:
            protected.update(_open_ring_files(proc_pid, RING))

        candidates = []
        for f in sorted(os.listdir(RING)):
            path = os.path.join(RING, f)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            if protected and os.path.realpath(path) in protected:
                continue
            candidates.append(path)
        if not candidates:
            break
        try:
            os.unlink(candidates[0])
            removed += 1
            with _lock_ctx(state_lock):
                st["ring_trimmed"] = st.get("ring_trimmed", 0) + 1
        except FileNotFoundError:
            continue
        except OSError:
            break
    return removed


def _newest_ring_label():
    if not os.path.isdir(RING):
        return None
    caps = sorted(
        f for f in os.listdir(RING)
        if f.startswith("cap_") and f.endswith(".pcap")
    )
    if not caps:
        return None
    stem = caps[-1][len("cap_"):-len(".pcap")]
    return stem


def _refresh_ring_state(st, state_lock=None, proc_pid=None):
    trim_ring(st, state_lock=state_lock, proc_pid=proc_pid)
    if not os.path.isdir(RING):
        n_files = 0
        n_bytes = 0
        newest = None
    else:
        n_files = len(os.listdir(RING))
        n_bytes = ring_bytes()
        newest = _newest_ring_label()
    with _lock_ctx(state_lock):
        st["ring_files"] = n_files
        st["ring_bytes"] = n_bytes
        if newest:
            st["last_rotation"] = newest


def _terminate_proc(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _run_capture_window(cmd, timeout_s=None, cwd=None, stop_event=None):
    proc = subprocess.Popen(
        cmd, cwd=QCS if cwd is None else cwd,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    _set_active_capture_pid(proc.pid)
    try:
        if timeout_s is None:
            if stop_event is None:
                proc.wait()
                return False
            while True:
                if stop_event.is_set():
                    _terminate_proc(proc)
                    return False
                try:
                    proc.wait(timeout=0.2)
                    return False
                except subprocess.TimeoutExpired:
                    continue
        if stop_event is None:
            proc.wait(timeout=timeout_s)
            return False
        deadline = time.monotonic() + timeout_s
        while True:
            if stop_event.is_set():
                _terminate_proc(proc)
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_proc(proc)
                return True
            try:
                proc.wait(timeout=min(0.2, remaining))
                return False
            except subprocess.TimeoutExpired:
                continue
    except subprocess.TimeoutExpired:
        _terminate_proc(proc)
        return True
    except Exception:
        _terminate_proc(proc)
        raise
    finally:
        _clear_active_capture_pid(proc.pid)


def capture_loop(fd, st, stop_event=None, state_lock=None):
    os.makedirs(RING, exist_ok=True)
    trim_stop = threading.Event()

    def _periodic_trim_loop():
        while not trim_stop.is_set() and (stop_event is None or not stop_event.is_set()):
            if trim_stop.wait(timeout=TRIM_INTERVAL_S):
                break
            if stop_event is not None and stop_event.is_set():
                break
            try:
                _refresh_ring_state(
                    st, state_lock=state_lock, proc_pid=_get_active_capture_pid()
                )
            except Exception as e:
                log("periodic trim_ring error:", e)

    trim_thread = threading.Thread(target=_periodic_trim_loop, daemon=True)
    trim_thread.start()

    try:
        while stop_event is None or not stop_event.is_set():
            pcap_tpl = os.path.join(RING, "cap_%Y%m%d_%H%M%S.pcap")
            cmd = [
                sys.executable, "qcsuper.py",
                "--tcp", "unix:" + SOCK_PATH,
                "--pcap-dump", pcap_tpl,
                "--dlf-dump", pcap_tpl + ".dlf",
                "--rotate-interval", str(ROTATE_S),
            ]
            with _lock_ctx(state_lock):
                st["capture_cmd"] = " ".join(cmd)
            t0 = time.monotonic()
            try:
                _run_capture_window(cmd, None, stop_event=stop_event)
            except Exception as e:
                with _lock_ctx(state_lock):
                    st["capture_error"] = str(e)
                if stop_event is not None:
                    if stop_event.wait(timeout=10):
                        break
                else:
                    time.sleep(10)
            _refresh_ring_state(st, state_lock=state_lock, proc_pid=None)
            if stop_event is not None and stop_event.is_set():
                break
            if time.monotonic() - t0 < 30:   # bridge dead or diag starved: back off, don't spin
                if stop_event is not None:
                    if stop_event.wait(timeout=20):
                        break
                else:
                    time.sleep(20)
    finally:
        trim_stop.set()
        trim_thread.join(timeout=2.0)


def main():
    os.makedirs(RING, exist_ok=True)
    state_lock = threading.Lock()
    st = {"started": time.strftime("%FT%T%z"), "status": "INIT", "bytes": 0,
          "sim": sim_state(), "diag_open": False}
    write_state(st, state_lock=state_lock)
    fd = open_diag()
    if fd is None:
        with state_lock:
            st["status"] = "DIAG_UNAVAILABLE"
        write_state(st, state_lock=state_lock)
        sys.exit(1)
    cur_sim = sim_state()
    with state_lock:
        st["diag_open"] = True
        st["sim"] = cur_sim
        st["status"] = "CAPTURE_STANDBY_NO_SIM" if cur_sim != "READY" else "CAPTURE_ARMED"
        st["note"] = "modem up, no SIM => no serving cell; DIAG logging active, ring recording; re-arm on sidecar sim=READY"

    bridge_exit = threading.Event()
    bridge_stop = threading.Event()
    capture_stop = threading.Event()
    shutdown_requested = threading.Event()

    prev_sigterm = None
    prev_sigint = None
    installed_signals = False
    if threading.current_thread() is threading.main_thread():
        def _handle_shutdown(signum, frame):
            shutdown_requested.set()
            capture_stop.set()

        prev_sigterm = signal.signal(signal.SIGTERM, _handle_shutdown)
        prev_sigint = signal.signal(signal.SIGINT, _handle_shutdown)
        installed_signals = True

    def _run_bridge():
        try:
            serve_diag(
                fd, st,
                stop_event=bridge_stop,
                exit_event=bridge_exit,
                state_lock=state_lock,
            )
        except Exception as e:
            with state_lock:
                st["diag_open"] = False
                st["diag_error"] = str(e)
            log("serve_diag terminated with error:", e)
        finally:
            bridge_exit.set()
            capture_stop.set()

    try:
        state_thread = threading.Thread(
            target=write_state_loop, args=(st, capture_stop), kwargs={"state_lock": state_lock}, daemon=True
        )
        state_thread.start()
        bridge_thread = threading.Thread(target=_run_bridge, daemon=True)
        bridge_thread.start()
        capture_loop(fd, st, stop_event=capture_stop, state_lock=state_lock)
        bridge_stop.set()
        bridge_thread.join(timeout=2.0)
        state_thread.join(timeout=1.0)
        clean_shutdown = shutdown_requested.is_set() and not st.get("diag_error")
        with state_lock:
            st["diag_open"] = False
            st["status"] = "STOPPED" if clean_shutdown else "DIAG_FAILED"
            st["ts"] = time.strftime("%FT%T%z")
        try:
            os.close(fd)
        except OSError:
            pass
        write_state(st, state_lock=state_lock)
        sys.exit(0 if clean_shutdown else 1)
    finally:
        if installed_signals:
            signal.signal(signal.SIGTERM, prev_sigterm)
            signal.signal(signal.SIGINT, prev_sigint)

def write_state_loop(st, stop_event=None, state_lock=None):
    while stop_event is None or not stop_event.is_set():
        cur_sim = sim_state()
        ts = time.strftime("%FT%T%z")
        with _lock_ctx(state_lock):
            st["sim"] = cur_sim
            if st.get("diag_open"):
                st["status"] = "CAPTURE_STANDBY_NO_SIM" if cur_sim != "READY" else "CAPTURE_ARMED"
            st["ts"] = ts
        write_state(st, state_lock=state_lock)
        if stop_event is not None:
            stop_event.wait(timeout=10)
        else:
            time.sleep(10)

if __name__ == "__main__":
    main()
