#!/usr/bin/env python3
"""Cooperative time-bounded monitor-mode lease helper for Ghost Deck daemons.

Coordinates temporary prima `con_mode=4` monitor-mode probes with production
daemons (`rf_collector.py`, `rf_watchdog.py`) without stopping or killing them
(which would trigger 20s relaunches by `deck_watchdog.sh` / `deck_supervisor.py`).

Guardrails:
- FAIL-OPEN: Missing, unreadable, symlinked, oversized, malformed, or expired
  lease files always resolve to inactive (`None` / `False`) so a stale file can
  never permanently disable station polling or alerting.
- BOUNDED: Enforces a hard upper bound on lease TTL (`MAX_LEASE_TTL_S`).
- STDLIB-ONLY: Python 3 standard library only; zero external dependencies.
"""

import json
import math
import os
import stat
import time
import uuid

DEFAULT_MONITOR_LEASE_PATH = "/data/adb/edge-core/monitor_lease.json"
DEFAULT_DURATION_S = 30
MAX_DURATION_S = 120
DEFAULT_DEADMAN_GRACE_S = 10
MAX_LEASE_TTL_S = 180
MAX_LEASE_BYTES = 16 * 1024


def build_lease_payload(
    duration_s=DEFAULT_DURATION_S,
    deadman_s=None,
    serial="",
    iface="wlan0",
    holder="adb_monitor_probe",
    now=None,
    lease_id=None,
):
    """Build a JSON-serializable time-bounded monitor lease dictionary."""
    if isinstance(duration_s, bool) or not isinstance(duration_s, (int, float)):
        raise ValueError("duration_s must be a positive number")
    duration_val = float(duration_s)
    if not math.isfinite(duration_val) or duration_val <= 0 or duration_val > MAX_DURATION_S:
        raise ValueError(f"duration_s must be in (0, {MAX_DURATION_S}]")

    if deadman_s is None:
        deadman_val = duration_val + DEFAULT_DEADMAN_GRACE_S
    else:
        if isinstance(deadman_s, bool) or not isinstance(deadman_s, (int, float)):
            raise ValueError("deadman_s must be a positive number")
        deadman_val = float(deadman_s)
        if not math.isfinite(deadman_val) or deadman_val < duration_val or deadman_val > MAX_LEASE_TTL_S:
            raise ValueError(f"deadman_s must be in [{duration_val}, {MAX_LEASE_TTL_S}]")

    created = float(time.time() if now is None else now)
    if not math.isfinite(created):
        raise ValueError("now must be finite")
    expires = created + deadman_val

    return {
        "version": 1,
        "lease_id": str(lease_id or uuid.uuid4().hex[:12]),
        "mode": "con_mode=4",
        "iface": str(iface or "wlan0"),
        "holder": str(holder or "adb_monitor_probe"),
        "serial": str(serial or ""),
        "created_at": round(created, 3),
        "expires_at": round(expires, 3),
        "duration_s": round(duration_val, 3),
        "deadman_s": round(deadman_val, 3),
    }


def parse_monitor_lease(data, now=None, max_ttl_s=MAX_LEASE_TTL_S):
    """Validate a parsed lease object and return it if active, else None (fail-open)."""
    if not isinstance(data, dict):
        return None

    exp_raw = data.get("expires_at")
    if isinstance(exp_raw, bool) or not isinstance(exp_raw, (int, float)):
        return None
    expires_at = float(exp_raw)
    if not math.isfinite(expires_at):
        return None

    now_ts = float(time.time() if now is None else now)
    if not math.isfinite(now_ts):
        return None

    remaining = expires_at - now_ts
    if remaining <= 0 or remaining > float(max_ttl_s):
        return None

    created_raw = data.get("created_at")
    if created_raw is not None:
        if isinstance(created_raw, bool) or not isinstance(created_raw, (int, float)):
            return None
        created_at = float(created_raw)
        if not math.isfinite(created_at) or expires_at <= created_at:
            return None
        if (expires_at - created_at) > float(max_ttl_s):
            return None

    return {
        "version": data.get("version", 1),
        "lease_id": str(data.get("lease_id", "")),
        "mode": str(data.get("mode", "con_mode=4")),
        "iface": str(data.get("iface", "wlan0")),
        "holder": str(data.get("holder", "")),
        "serial": str(data.get("serial", "")),
        "created_at": float(created_raw) if created_raw is not None else None,
        "expires_at": expires_at,
        "remaining_s": round(remaining, 3),
    }


def read_active_monitor_lease(
    path=DEFAULT_MONITOR_LEASE_PATH,
    now=None,
    max_bytes=MAX_LEASE_BYTES,
    max_ttl_s=MAX_LEASE_TTL_S,
):
    """Read and validate a monitor lease file. Always fails open to None on error/expiry."""
    if not path:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > max_bytes:
            return None
        chunks = []
        total = 0
        limit = max_bytes + 1
        while total < limit:
            chunk = os.read(fd, min(4096, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            return None
        raw = b"".join(chunks).decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    try:
        doc = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return parse_monitor_lease(doc, now=now, max_ttl_s=max_ttl_s)


def is_monitor_lease_active(
    path=DEFAULT_MONITOR_LEASE_PATH,
    now=None,
    max_bytes=MAX_LEASE_BYTES,
    max_ttl_s=MAX_LEASE_TTL_S,
):
    """Return True iff an active, valid, unexpired monitor lease exists at path."""
    return (
        read_active_monitor_lease(
            path=path, now=now, max_bytes=max_bytes, max_ttl_s=max_ttl_s
        )
        is not None
    )
