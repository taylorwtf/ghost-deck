#!/usr/bin/env python3
"""host_bridge_client.py - Chroot-side IPC client for the Android host bridge daemon.

Communicates exclusively via atomic file writes in the bind-mounted root-only
bridge directory (/run/host-bridge by default, overridable via DECK_HOST_BRIDGE_DIR).
"""

import json
import os
import secrets
import time

DEFAULT_BRIDGE_DIR = "/run/host-bridge"
DEFAULT_SNAPSHOT_MAX_AGE_S = 45.0

ALLOWED_ACTIONS = frozenset(
    {
        "reload_kiosk",
        "kiosk_recover",
        "restart_chroot",
        "guard_toggle",
        "persist_decode",
        "ptt_start",
        "ptt_stop",
    }
)


def get_bridge_dir(bridge_dir=None):
    if bridge_dir:
        return bridge_dir
    return os.environ.get("DECK_HOST_BRIDGE_DIR", DEFAULT_BRIDGE_DIR)


def get_max_age(max_age=None):
    if max_age is not None:
        return float(max_age)
    try:
        return float(os.environ.get("DECK_BRIDGE_MAX_AGE_S", str(DEFAULT_SNAPSHOT_MAX_AGE_S)))
    except ValueError:
        return DEFAULT_SNAPSHOT_MAX_AGE_S


def _atomic_write_json(target_path, payload):
    parent = os.path.dirname(target_path)
    tmp_name = f".tmp.{os.getpid()}.{secrets.token_hex(6)}"
    tmp_path = os.path.join(parent, tmp_name)
    data = json.dumps(payload, separators=(",", ":")).encode("utf-8") + b"\n"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.replace(tmp_path, target_path)


def _read_json_regular(path):
    if os.path.islink(path):
        return None, "STANDBY_SYMLINK"
    if not os.path.isfile(path):
        return None, "STANDBY_MISSING"
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh), "OK"
    except Exception:
        return None, "STANDBY_CORRUPT"


def is_bridge_alive(bridge_dir=None, max_age=None):
    bdir = get_bridge_dir(bridge_dir)
    limit = get_max_age(max_age)
    status_path = os.path.join(bdir, "snapshots", "bridge_status.json")
    data, err = _read_json_regular(status_path)
    if data is None:
        return False, err
    if data.get("status") != "LIVE":
        return False, "STANDBY_NOT_LIVE"
    ts = data.get("ts")
    if not isinstance(ts, (int, float)):
        return False, "STANDBY_INVALID_TS"
    age = time.time() - float(ts)
    if age > limit or age < -30:
        return False, "STANDBY_STALE"
    return True, "LIVE"


def read_snapshot(name, bridge_dir=None, max_age=None):
    bdir = get_bridge_dir(bridge_dir)
    limit = get_max_age(max_age)
    snap_path = os.path.join(bdir, "snapshots", f"{name}.json")
    data, err = _read_json_regular(snap_path)
    if data is None:
        return None, err
    if not data.get("ok"):
        return None, "STANDBY_" + str(data.get("error") or "SNAPSHOT_ERROR").upper()
    ts = data.get("ts")
    if not isinstance(ts, (int, float)):
        return None, "STANDBY_INVALID_TS"
    age = time.time() - float(ts)
    if age > limit or age < -30:
        return None, "STANDBY_STALE"
    return data, "LIVE"


def enqueue_action(action, params=None, bridge_dir=None, wait=False, timeout=8.0, require_alive=True):
    if action not in ALLOWED_ACTIONS:
        return {"ok": False, "err": "unknown_action"}

    bdir = get_bridge_dir(bridge_dir)
    req_dir = os.path.join(bdir, "requests")
    resp_dir = os.path.join(bdir, "responses")

    if require_alive:
        alive, reason = is_bridge_alive(bridge_dir=bdir)
        if not alive:
            return {"ok": False, "status": "STANDBY", "err": f"host_bridge_unavailable:{reason}"}

    if os.path.islink(req_dir) or not os.path.isdir(req_dir):
        return {"ok": False, "status": "STANDBY", "err": "host_bridge_req_dir_missing"}

    req_id = f"{int(time.time() * 1000)}_{secrets.token_hex(6)}"
    payload = {"id": req_id, "action": action, "ts": round(time.time(), 3)}
    if params:
        for k, v in params.items():
            if k in ("id", "action", "ts"):
                continue
            payload[k] = v

    req_path = os.path.join(req_dir, f"{req_id}.json")
    try:
        _atomic_write_json(req_path, payload)
    except OSError as exc:
        return {"ok": False, "status": "STANDBY", "err": f"host_bridge_write_failed:{exc}"}

    if not wait:
        return {"ok": True, "queued": True, "request_id": req_id, "action": action}

    resp_path = os.path.join(resp_dir, f"{req_id}.json")
    deadline = time.time() + float(timeout)
    while time.time() < deadline:
        if os.path.isfile(resp_path) and not os.path.islink(resp_path):
            try:
                with open(resp_path, "r", encoding="utf-8") as fh:
                    resp = json.load(fh)
                try:
                    os.unlink(resp_path)
                except OSError:
                    pass
                return resp
            except Exception:
                pass
        time.sleep(0.05)

    return {"ok": False, "status": "STANDBY", "err": "host_bridge_timeout", "request_id": req_id}
