#!/usr/bin/env python3
import json
import os
import re
import struct
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:8099/"          # adb-reversed i9 http.server
OUT = "/root/deck/lte/usb_ring"
STATE_F = "/data/adb/edge-core/usb_pull_state.json"
CAP = 250 * 1024 * 1024
POLL_INTERVAL = 45
MIN_RETRY_SLEEP = 5
MAX_RETRY_SLEEP = 60

PCAP_MAGICS = (
    b"\xd4\xc3\xb2\xa1",  # little-endian microsecond PCAP
    b"\xa1\xb2\xc3\xd4",  # big-endian microsecond PCAP
    b"\x4d\x3c\xb2\xa1",  # little-endian nanosecond PCAP
    b"\xa1\xb2\x3c\x4d",  # big-endian nanosecond PCAP
    b"\x0a\x0d\x0d\x0a",  # PCAPNG Section Header Block
)

HTML_PREFIXES = (
    b"<!doctype",
    b"<html",
    b"<head",
    b"<body",
    b"<title",
    b"<script",
    b"<?xml",
)


def _base_url():
    return BASE if BASE.endswith("/") else BASE + "/"


def _now_ts():
    return time.strftime("%FT%T%z")


def _read_last_ok_ts():
    try:
        with open(STATE_F, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data.get("last_ok_ts")
    except Exception:
        pass
    return None


def _count_files():
    try:
        return sum(
            1
            for name in os.listdir(OUT)
            if not name.endswith(".part") and os.path.isfile(os.path.join(OUT, name))
        )
    except OSError:
        return 0


def write_state(state):
    parent = os.path.dirname(STATE_F)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = STATE_F + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, STATE_F)


def is_html_payload(data):
    if not data:
        return False
    head = data[:256].lstrip().lower()
    return any(head.startswith(prefix) for prefix in HTML_PREFIXES)


def validate_pcap(data):
    if len(data) < 24:
        return False, "pcap too short"
    if data[:4] not in PCAP_MAGICS:
        return False, f"invalid pcap magic: {data[:4].hex()}"
    return True, None


def validate_dlf(data):
    if len(data) < 12:
        return False, "dlf too short"
    pos = 0
    records = 0
    while pos + 12 <= len(data):
        ln, lt = struct.unpack_from("<HH", data, pos)
        if ln < 12 or lt == 0:
            return False, f"invalid dlf header at {pos} (len={ln}, type=0x{lt:04x})"
        if pos + ln > len(data):
            if records == 0:
                return False, f"truncated first dlf record (need {ln}, have {len(data) - pos})"
            break
        pos += ln
        records += 1
    if records == 0:
        return False, "no valid dlf records"
    return True, None


def validate_payload(filename, content_type, data):
    ctype = (content_type or "").lower()
    if "text/html" in ctype:
        return False, f"rejected html content-type: {ctype}"
    if is_html_payload(data):
        return False, "rejected html document body"
    if filename.endswith(".pcap"):
        return validate_pcap(data)
    if filename.endswith(".dlf"):
        return validate_dlf(data)
    return False, f"unsupported file type: {filename}"


def _is_safe_capture_name(name):
    if not name or "/" in name or "\\" in name or ".." in name:
        return False
    if name.startswith(".") or name.endswith(".part"):
        return False
    return os.path.basename(name) == name and name.endswith((".pcap", ".dlf"))


def listing():
    """Fetch directory listing from BASE.

    Returns (files, status, error):
      - (list[str], "ok", None) on valid directory listing
      - (None, "payload_rejected", reason) if server serves non-directory HTML
      - (None, "channel_down", reason) on network or non-200 HTTP failure
    """
    try:
        with urllib.request.urlopen(_base_url(), timeout=8) as resp:
            if resp.status != 200:
                return None, "channel_down", f"listing HTTP {resp.status}"
            raw = resp.read()
    except Exception as e:
        return None, "channel_down", str(e)[:200]

    html_text = raw.decode("utf-8", "ignore")
    hrefs = re.findall(r'href="([^"/]+?)"', html_text)
    files = []
    for href in hrefs:
        name = urllib.parse.unquote(href)
        if _is_safe_capture_name(name):
            files.append(name)

    if not files:
        low = html_text.lower()
        looks_like_dir = ("directory listing" in low) or ("<ul>" in low)
        if is_html_payload(raw) and not looks_like_dir:
            return None, "payload_rejected", "unexpected html on listing endpoint"

    return files, "ok", None


def remote_head(filename):
    """Query remote file metadata via HTTP HEAD.

    Returns (size_or_none, content_type, ok_or_fallback, error):
      - ok_or_fallback == "ok": HEAD succeeded with 200 and non-HTML Content-Type
      - ok_or_fallback == "fallback_get": server does not support HEAD (405/501)
      - ok_or_fallback == "rejected": HEAD returned HTML or invalid response
      - ok_or_fallback == "error": transient error
    """
    url = _base_url() + urllib.parse.quote(filename)
    req = urllib.request.Request(url, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status != 200:
                return None, "", "rejected", f"HEAD HTTP {resp.status} for {filename}"
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "text/html" in ctype:
                return None, ctype, "rejected", f"HEAD html content-type for {filename}: {ctype}"
            cl = resp.headers.get("Content-Length")
            size = int(cl) if cl is not None and cl.strip().isdigit() else None
            return size, ctype, "ok", None
    except urllib.error.HTTPError as e:
        if e.code in (405, 501):
            return None, "", "fallback_get", None
        return None, "", "rejected", f"HEAD HTTP {e.code} for {filename}"
    except Exception as e:
        return None, "", "error", f"HEAD failed for {filename}: {str(e)[:160]}"


def _enforce_cap():
    entries = [
        os.path.join(OUT, x)
        for x in os.listdir(OUT)
        if not x.endswith(".part") and os.path.isfile(os.path.join(OUT, x))
    ]
    fs = sorted(entries, key=os.path.getmtime, reverse=True)
    tot = 0
    kept = 0
    for p in fs:
        try:
            sz = os.path.getsize(p)
        except OSError:
            continue
        tot += sz
        if tot > CAP:
            try:
                os.unlink(p)
            except OSError:
                pass
        else:
            kept += 1
    return kept


def sync():
    os.makedirs(OUT, exist_ok=True)
    now_ts = _now_ts()
    prev_ok_ts = _read_last_ok_ts()

    files, list_status, list_err = listing()
    if files is None:
        state = {
            "status": list_status,
            "ts": now_ts,
            "last_ok_ts": prev_ok_ts,
            "pulled": 0,
            "updated": 0,
            "rejected": 1 if list_status == "payload_rejected" else 0,
            "files": _count_files(),
            "error": list_err,
        }
        write_state(state)
        return state

    pulled = 0
    updated = 0
    rejected = 0
    last_error = None

    for f in files:
        dst = os.path.join(OUT, f)
        exists = os.path.isfile(dst)
        local_sz = os.path.getsize(dst) if exists else -1
        if exists:
            rem_sz, _ctype, head_status, head_err = remote_head(f)
            if head_status == "rejected":
                rejected += 1
                last_error = head_err
                continue
            if head_status == "error":
                last_error = head_err
                continue
            if head_status == "ok" and rem_sz is not None and rem_sz <= local_sz:
                continue

        tmp = os.path.join(OUT, f + ".part")
        url = _base_url() + urllib.parse.quote(f)
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                if resp.status != 200:
                    rejected += 1
                    last_error = f"GET HTTP {resp.status} for {f}"
                    continue
                ctype = resp.headers.get("Content-Type") or ""
                data = resp.read()

            valid, reason = validate_payload(f, ctype, data)
            if not valid:
                rejected += 1
                last_error = f"{f}: {reason}"
                continue

            if exists and len(data) <= local_sz:
                continue

            with open(tmp, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, dst)
            if exists:
                updated += 1
            else:
                pulled += 1
        except urllib.error.HTTPError as e:
            rejected += 1
            last_error = f"GET HTTP {e.code} for {f}"
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
        except Exception as e:
            last_error = f"{f}: {str(e)[:160]}"
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass

    kept = _enforce_cap()
    if rejected > 0:
        status = "payload_rejected"
        last_ok_ts = prev_ok_ts
    elif last_error is not None:
        status = "error"
        last_ok_ts = prev_ok_ts
    else:
        status = "ok"
        last_ok_ts = now_ts

    state = {
        "status": status,
        "ts": now_ts,
        "last_ok_ts": last_ok_ts,
        "pulled": pulled,
        "updated": updated,
        "rejected": rejected,
        "files": kept,
        "error": last_error,
    }
    write_state(state)
    return state


def run_loop(poll_interval=POLL_INTERVAL, min_retry=MIN_RETRY_SLEEP, max_retry=MAX_RETRY_SLEEP):
    retry_sleep = min_retry
    while True:
        try:
            res = sync()
            if isinstance(res, dict) and res.get("status") == "ok":
                retry_sleep = min_retry
                time.sleep(poll_interval)
            else:
                time.sleep(retry_sleep)
                retry_sleep = min(max_retry, retry_sleep * 2)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            try:
                write_state({
                    "status": "error",
                    "ts": _now_ts(),
                    "last_ok_ts": _read_last_ok_ts(),
                    "pulled": 0,
                    "updated": 0,
                    "rejected": 0,
                    "files": _count_files(),
                    "error": str(e)[:200],
                })
            except Exception:
                pass
            time.sleep(retry_sleep)
            retry_sleep = min(max_retry, retry_sleep * 2)


if __name__ == "__main__":
    run_loop()

