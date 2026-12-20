import json, os, re, subprocess, sys, time, urllib.request

_DECK_DIR = os.path.dirname(os.path.abspath(__file__))
if _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)
from state_io import atomic_update_json

BASE = "http://127.0.0.1:8099/"          # adb-reversed i9 http.server
OUT = "/root/deck/lte/usb_ring"
STATE = "/data/adb/edge-core/usb_pull_state.json"
CAP = 250 * 1024 * 1024
CHUNK_SIZE = 64 * 1024
MAX_EVICTED = 2000


def listing():
    try:
        with urllib.request.urlopen(BASE, timeout=8) as resp:
            html = resp.read().decode("utf-8", "replace")
        return re.findall(r'href="([^"/]+?)"', html)
    except Exception:
        return None


def _load_state():
    try:
        with open(STATE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return None


def _load_evicted(prev_state=None):
    data = prev_state if isinstance(prev_state, dict) else _load_state()
    if isinstance(data, dict) and isinstance(data.get("evicted"), list):
        return [x for x in data["evicted"] if isinstance(x, str)][-MAX_EVICTED:]
    return []


def _ring_files():
    if not os.path.isdir(OUT):
        return []
    return [x for x in os.listdir(OUT) if not x.endswith(".part")]


def _stream_download(name, dst_path):
    tmp = os.path.join(OUT, "%s.%d.part" % (name, os.getpid()))
    try:
        with urllib.request.urlopen(BASE + name, timeout=60) as resp:
            with open(tmp, "wb") as fh:
                while True:
                    chunk = resp.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    fh.write(chunk)
                fh.flush()
                os.fsync(fh.fileno())
        os.replace(tmp, dst_path)
        return True
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def sync():
    os.makedirs(OUT, exist_ok=True)
    prev_state = _load_state()
    files = listing()
    if files is None:
        ring_count = len(_ring_files())
        if (
            isinstance(prev_state, dict)
            and prev_state.get("status") == "channel_down"
            and prev_state.get("files") == ring_count
            and prev_state.get("pulled") == 0
            and os.path.exists(STATE)
        ):
            return "channel_down"

        def _mark_down(prev):
            prev = prev if isinstance(prev, dict) else {}
            evicted = prev.get("evicted") if isinstance(prev.get("evicted"), list) else []
            evicted = [x for x in evicted if isinstance(x, str)][-MAX_EVICTED:]
            return {
                "ts": time.strftime("%FT%T%z"),
                "status": "channel_down",
                "pulled": 0,
                "files": ring_count,
                "evicted": evicted,
            }
        atomic_update_json(
            STATE,
            _mark_down,
            default=dict,
            skip_if_unchanged=True,
            ignore_keys=("ts",),
        )
        return "channel_down"

    prev_evicted = _load_evicted(prev_state)
    evicted = list(prev_evicted)
    evicted_set = set(evicted)
    newly_evicted = []
    got = 0
    for f in files:
        if not f.endswith((".pcap", ".dlf")):
            continue
        if f in evicted_set:
            continue
        dst = os.path.join(OUT, f)
        if os.path.exists(dst):
            continue
        if _stream_download(f, dst):
            got += 1

    # cap
    ring_paths = [os.path.join(OUT, x) for x in _ring_files()]
    fs = sorted(ring_paths, key=lambda p: (os.path.getmtime(p), os.path.basename(p)), reverse=True)
    tot = 0
    for p in fs:
        try:
            sz = os.path.getsize(p)
        except OSError:
            continue
        tot += sz
        if tot > CAP:
            name = os.path.basename(p)
            try:
                os.unlink(p)
                if name not in evicted_set:
                    evicted.append(name)
                    evicted_set.add(name)
                    newly_evicted.append(name)
            except OSError:
                pass

    bounded_evicted = evicted[-MAX_EVICTED:]
    ring_count = len(_ring_files())
    if (
        got == 0
        and not newly_evicted
        and bounded_evicted == prev_evicted
        and isinstance(prev_state, dict)
        and prev_state.get("status") == "ok"
        and prev_state.get("files") == ring_count
        and os.path.exists(STATE)
    ):
        return got

    def _mark_ok(_prev):
        return {
            "ts": time.strftime("%FT%T%z"),
            "status": "ok",
            "pulled": got,
            "files": ring_count,
            "evicted": bounded_evicted,
        }

    atomic_update_json(
        STATE,
        _mark_ok,
        default=dict,
        skip_if_unchanged=True,
        ignore_keys=("ts",),
    )
    return got


def main():
    os.makedirs(OUT, exist_ok=True)
    while True:
        sync()
        time.sleep(45)


if __name__ == "__main__":
    main()
