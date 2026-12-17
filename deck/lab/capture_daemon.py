#!/usr/bin/env python3
"""deck/lab/capture_daemon.py — Offline-first, monotonic-aligned RF & motion session recorder.

Records unthrottled 15 s Wi-Fi scans, LTE PHY/MIB observations (with raw qc_ts and
qc_offset-aligned qc_aligned_ts), GNSS observations, 1 s IMU ticks, and 30 s / step-triggered
clock anchors into /root/deck/lab/datasets.db (WAL mode).

Operating rules:
  - ZERO-MOCK: Never fabricate or interpolate missing sensor values.
  - OFFLINE-FIRST: Python 3.10 standard library only; no network calls.
  - SELF-HEALING: flock single-instance guard; automatically resumes ACTIVE sessions
    after crash or reboot.
"""

import argparse
import fcntl
import json
import os
import socket
import sqlite3
import struct
import subprocess
import sys
import time

if not __package__:
    _DECK_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _DECK_ROOT not in sys.path:
        sys.path.insert(0, _DECK_ROOT)
    from lab import (  # type: ignore
        DEFAULT_BOOT_ID_PATH,
        DEFAULT_DECODE_STATE,
        DEFAULT_GNSS_JSONL,
        DEFAULT_LAB_DB,
        DEFAULT_LOCK_PATH,
        DEFAULT_MODEM_JSONL,
        DEFAULT_RF_DB,
        DEFAULT_RING_DIRS,
        DEFAULT_SENSORS_JSONL,
    )
    from lab.store import (  # type: ignore
        align_qc_ts,
        get_active_session,
        get_boot_id,
        init_db,
        insert_clock_anchor,
        load_qc_offset,
    )
else:
    from . import (
        DEFAULT_BOOT_ID_PATH,
        DEFAULT_DECODE_STATE,
        DEFAULT_GNSS_JSONL,
        DEFAULT_LAB_DB,
        DEFAULT_LOCK_PATH,
        DEFAULT_MODEM_JSONL,
        DEFAULT_RF_DB,
        DEFAULT_RING_DIRS,
        DEFAULT_SENSORS_JSONL,
    )
    from .store import (
        align_qc_ts,
        get_active_session,
        get_boot_id,
        init_db,
        insert_clock_anchor,
        load_qc_offset,
    )

WIFI_SOCK = "/data/misc/wifi/sockets/wlan0"
OUI_PATH = "/root/deck/oui.txt"
QC_EPOCH = 315964800
LOG_PHY_SERING = 0xB112
PHY_RSSI_OFF = 17
PHY_RSSI2_OFF = 22

WIFI_CADENCE_S = 15.0
ANCHOR_CADENCE_S = 30.0
CLOCK_STEP_THRESHOLD_S = 1.0
STANDBY_CADENCE_S = 30.0
TICK_SLEEP_S = 1.0


def qc_ts(q):
    """Convert Qualcomm 64-bit DIAG timestamp to GPS-epoch seconds (matches lte_decode.qc_ts)."""
    return (q >> 20) / 50.0 + QC_EPOCH + (q & 0xFFFFF) / 0x100000


def load_oui(path=OUI_PATH):
    mapping = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for ln in fh:
                if ln.startswith("#") or not ln.strip():
                    continue
                parts = ln.split(None, 2)
                if len(parts) >= 2:
                    hexs = parts[0].replace("-", "").upper()
                    mapping[hexs[:6]] = parts[2].strip() if len(parts) > 2 else parts[1]
    except OSError:
        pass
    return mapping


def mhz_to_chan(mhz):
    if mhz is None:
        return None
    if mhz < 2500:
        return 14 if mhz == 2484 else (mhz - 2407) // 5
    return (mhz - 5000) // 5


def _wpa_cmd(cmd, sock_path=WIFI_SOCK):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    tmp = f"/data/misc/wifi/sockets/wpc_lab_{os.getpid()}"
    try:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        s.bind(tmp)
        os.chmod(tmp, 0o666)
        s.connect(sock_path)
        s.sendall(cmd.encode("utf-8"))
        s.settimeout(4.0)
        out = []
        while True:
            try:
                d = s.recv(4096)
            except socket.timeout:
                break
            if not d:
                break
            out.append(d.decode("utf-8", "replace"))
            if len(d) < 4096:
                break
        return "\n".join(out)
    except Exception as e:
        return "ERR " + str(e)
    finally:
        s.close()
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _dumpsys_bss():
    try:
        res = subprocess.run(
            ["/system/bin/sh", "-c", "dumpsys wifi"],
            capture_output=True,
            timeout=15,
        )
        out = res.stdout.decode("utf-8", "replace")
    except Exception:
        return []
    rows = []
    started = False
    for ln in out.splitlines():
        if ln.strip().startswith("BSSID"):
            started = True
            continue
        if not started:
            continue
        p = ln.split()
        if len(p) < 5 or ":" not in p[0]:
            if rows:
                break
            continue
        try:
            mhz = int(p[1])
            rssi = int(p[2])
        except ValueError:
            continue
        ssid = " ".join(p[4:-1]) if len(p) > 5 else "<hidden>"
        rows.append(
            {
                "bssid": p[0],
                "ssid": ssid,
                "mhz": mhz,
                "chan": mhz_to_chan(mhz),
                "rssi": rssi,
                "cipher": "?",
            }
        )
    return rows


def scan_wifi_live(oui=None, sock_path=WIFI_SOCK):
    """Query live Wi-Fi scan results via wpa_supplicant or dumpsys fallback.

    Returns (source, rows) where rows is a list of dicts or empty list if unavailable.
    """
    oui = oui or {}
    raw = _wpa_cmd("SCAN_RESULTS", sock_path=sock_path)
    if raw and not raw.startswith("ERR") and "FAIL" not in raw:
        rows = []
        for ln in raw.splitlines()[1:]:
            p = ln.split("\t")
            if len(p) < 5:
                continue
            bssid, freq, _q, lvl, ss_enc = p[0], p[1], p[2], p[3], p[4]
            try:
                mhz = int(freq)
                rssi = int(lvl)
            except ValueError:
                continue
            enc = ss_enc.split()[0] if ss_enc else "?"
            ssid = ss_enc[len(enc):].strip() or "<hidden>"
            b6 = bssid.replace(":", "")[:6].upper()
            rows.append(
                {
                    "bssid": bssid,
                    "ssid": ssid,
                    "mhz": mhz,
                    "chan": mhz_to_chan(mhz),
                    "rssi": rssi,
                    "cipher": enc,
                    "vendor": oui.get(b6, ""),
                }
            )
        if rows:
            _wpa_cmd("SCAN", sock_path=sock_path)
            return "wpa_ctrl", rows

    ds_rows = _dumpsys_bss()
    if ds_rows:
        for r in ds_rows:
            b6 = r["bssid"].replace(":", "")[:6].upper()
            r["vendor"] = oui.get(b6, "")
        return "dumpsys", ds_rows
    return "none", []


class JsonlTailer:
    """Incremental JSONL file tailer that handles missing files, rotation, and partial lines."""

    def __init__(self, path, start_at_end=False):
        self.path = path
        self.offset = 0
        self._inode = None
        if start_at_end:
            self.seek_end()

    def seek_end(self):
        try:
            st = os.stat(self.path)
            self.offset = st.st_size
            self._inode = st.st_ino
        except OSError:
            self.offset = 0
            self._inode = None

    def read_new(self):
        try:
            st = os.stat(self.path)
        except OSError:
            return []
        if self._inode is not None and st.st_ino != self._inode:
            self.offset = 0
        if st.st_size < self.offset:
            self.offset = 0
        self._inode = st.st_ino
        if st.st_size == self.offset:
            return []
        records = []
        try:
            with open(self.path, "rb") as fh:
                fh.seek(self.offset)
                chunk = fh.read()
        except OSError:
            return []
        if not chunk:
            return []
        last_nl = chunk.rfind(b"\n")
        if last_nl == -1:
            return []
        complete = chunk[: last_nl + 1]
        self.offset += len(complete)
        for line in complete.splitlines():
            text = line.decode("utf-8", "replace").strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
                if isinstance(obj, dict):
                    records.append(obj)
            except ValueError:
                continue
        return records


class DlfRingTailer:
    """Incremental DLF ring reader for 0xB112 PHY RSSI records with raw Qualcomm timestamps."""

    def __init__(self, ring_dirs, start_at_end=False):
        self.ring_dirs = tuple(ring_dirs)
        self.offsets = {}
        if start_at_end:
            self.seek_end()

    def seek_end(self):
        for d in self.ring_dirs:
            try:
                for name in sorted(os.listdir(d)):
                    if not name.endswith(".dlf"):
                        continue
                    p = os.path.join(d, name)
                    try:
                        self.offsets[p] = os.path.getsize(p)
                    except OSError:
                        pass
            except OSError:
                continue

    def read_new_phy(self):
        samples = []
        for d in self.ring_dirs:
            try:
                names = sorted(os.listdir(d))
            except OSError:
                continue
            for name in names:
                if not name.endswith(".dlf"):
                    continue
                path = os.path.join(d, name)
                try:
                    sz = os.path.getsize(path)
                except OSError:
                    continue
                off = self.offsets.get(path, 0)
                if off > sz:
                    off = 0
                if off >= sz:
                    continue
                try:
                    with open(path, "rb") as fh:
                        fh.seek(off)
                        while True:
                            h = fh.read(12)
                            if len(h) < 12:
                                break
                            ln, lt = struct.unpack("<HH", h[:4])
                            if ln < 12 or off + ln > sz:
                                break
                            body = fh.read(ln - 12)
                            if len(body) < ln - 12:
                                break
                            off += ln
                            if lt == LOG_PHY_SERING and len(body) >= PHY_RSSI_OFF + 1:
                                q = struct.unpack("<Q", h[4:12])[0]
                                raw_ts = qc_ts(q)
                                v = body[PHY_RSSI_OFF]
                                rssi = v - 256 if v >= 128 else v
                                r2 = None
                                if len(body) >= PHY_RSSI2_OFF + 1:
                                    v2 = body[PHY_RSSI2_OFF]
                                    cand = v2 - 256 if v2 >= 128 else v2
                                    if -140 <= cand <= -20:
                                        r2 = cand
                                if -140 <= rssi <= -20:
                                    samples.append(
                                        {
                                            "qc_ts": raw_ts,
                                            "rssi": rssi,
                                            "rssi_ant2": r2,
                                        }
                                    )
                    self.offsets[path] = off
                except OSError:
                    continue
        return samples


def acquire_lock(lock_path=DEFAULT_LOCK_PATH):
    """Acquire non-blocking exclusive flock; returns open file object or None if busy."""
    parent = os.path.dirname(os.path.abspath(lock_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    fh = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    fh.write(f"{os.getpid()}\n")
    fh.flush()
    return fh


class CaptureDaemon:
    """Session-aware multi-sensor capture engine for deck/lab/."""

    def __init__(
        self,
        db_path=DEFAULT_LAB_DB,
        decode_state_path=DEFAULT_DECODE_STATE,
        rf_db_path=DEFAULT_RF_DB,
        modem_jsonl=DEFAULT_MODEM_JSONL,
        gnss_jsonl=DEFAULT_GNSS_JSONL,
        sensors_jsonl=DEFAULT_SENSORS_JSONL,
        ring_dirs=DEFAULT_RING_DIRS,
        boot_id_path=DEFAULT_BOOT_ID_PATH,
        oui_path=OUI_PATH,
        wifi_cadence_s=WIFI_CADENCE_S,
        anchor_cadence_s=ANCHOR_CADENCE_S,
        clock_step_threshold_s=CLOCK_STEP_THRESHOLD_S,
        standby_cadence_s=STANDBY_CADENCE_S,
        wall_fn=time.time,
        mono_fn=time.monotonic_ns,
        wifi_scanner=None,
        tail_from_end=False,
    ):
        self.db_path = db_path
        self.decode_state_path = decode_state_path
        self.rf_db_path = rf_db_path
        self.boot_id_path = boot_id_path
        self.wifi_cadence_s = float(wifi_cadence_s)
        self.anchor_cadence_s = float(anchor_cadence_s)
        self.clock_step_threshold_s = float(clock_step_threshold_s)
        self.standby_cadence_s = float(standby_cadence_s)
        self.wall_fn = wall_fn
        self.mono_fn = mono_fn
        self.oui = load_oui(oui_path)
        self.wifi_scanner = wifi_scanner or (lambda: scan_wifi_live(self.oui))

        self.conn = init_db(db_path)
        self.modem_tailer = JsonlTailer(modem_jsonl, start_at_end=tail_from_end)
        self.gnss_tailer = JsonlTailer(gnss_jsonl, start_at_end=tail_from_end)
        self.sensors_tailer = JsonlTailer(sensors_jsonl, start_at_end=tail_from_end)
        self.dlf_tailer = DlfRingTailer(ring_dirs, start_at_end=tail_from_end)

        self._active_session_id = None
        self._scan_seq = 0
        self._last_wifi_mono_ns = None
        self._last_anchor_mono_ns = None
        self._prev_boot_id = None
        self._prev_mono_ns = None
        self._prev_wall_ts = None

        self._last_rfdb_phy_rowid = 0
        self._last_rfdb_mib_rowid = 0
        self._seen_modem_mib_ts = set()
        self._seen_modem_phy_ts = set()

        self._last_lte_live_mono_ns = None
        self._last_lte_standby_mono_ns = None
        self._last_gnss_obs_mono_ns = None
        self._last_gnss_standby_mono_ns = None
        self._last_imu_obs_mono_ns = None
        self._last_imu_standby_mono_ns = None

        if tail_from_end:
            self._init_rfdb_watermarks()

    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def _init_rfdb_watermarks(self):
        if not self.rf_db_path or not os.path.exists(self.rf_db_path):
            return
        try:
            rc = sqlite3.connect(f"file:{self.rf_db_path}?mode=ro", uri=True, timeout=5)
            try:
                r = rc.execute("SELECT MAX(rowid) FROM phy").fetchone()
                if r and r[0] is not None:
                    self._last_rfdb_phy_rowid = int(r[0])
            except sqlite3.Error:
                pass
            try:
                r = rc.execute("SELECT MAX(rowid) FROM mib").fetchone()
                if r and r[0] is not None:
                    self._last_rfdb_mib_rowid = int(r[0])
            except sqlite3.Error:
                pass
            rc.close()
        except sqlite3.Error:
            pass

    def _attach_session(self, session_id, boot_id, mono_ns, wall_ts):
        """Attach to (or resume) an ACTIVE session, recording boot_change or daemon_resume anchors."""
        self._active_session_id = session_id
        self._scan_seq = int(
            self.conn.execute(
                "SELECT COALESCE(MAX(scan_seq), 0) FROM wifi_scans WHERE session_id = ?",
                (session_id,),
            ).fetchone()[0]
        )
        self._last_wifi_mono_ns = None
        self._last_lte_live_mono_ns = None
        self._last_lte_standby_mono_ns = None
        self._last_gnss_obs_mono_ns = None
        self._last_gnss_standby_mono_ns = None
        self._last_imu_obs_mono_ns = None
        self._last_imu_standby_mono_ns = None
        self._seen_modem_mib_ts.clear()
        self._seen_modem_phy_ts.clear()

        last_anchor = self.conn.execute(
            "SELECT boot_id, mono_ns, wall_ts, reason FROM clock_anchors "
            "WHERE session_id = ? ORDER BY id DESC LIMIT 1",
            (session_id,),
        ).fetchone()

        if last_anchor is None:
            insert_clock_anchor(
                self.conn,
                session_id=session_id,
                boot_id=boot_id,
                mono_ns=mono_ns,
                wall_ts=wall_ts,
                discontinuity=0,
                reason="daemon_attach",
                commit=False,
            )
            self._last_anchor_mono_ns = mono_ns
        elif last_anchor["boot_id"] != boot_id:
            insert_clock_anchor(
                self.conn,
                session_id=session_id,
                boot_id=boot_id,
                mono_ns=mono_ns,
                wall_ts=wall_ts,
                delta_mono_s=None,
                delta_wall_s=wall_ts - float(last_anchor["wall_ts"]),
                drift_s=None,
                discontinuity=1,
                reason="boot_change",
                commit=False,
            )
            self._last_anchor_mono_ns = mono_ns
        else:
            # Same boot: if we resumed after a daemon crash (not immediately after session_start)
            d_mono = (mono_ns - int(last_anchor["mono_ns"])) / 1e9
            d_wall = wall_ts - float(last_anchor["wall_ts"])
            if last_anchor["reason"] != "session_start" or abs(d_wall - d_mono) > self.clock_step_threshold_s:
                drift = d_wall - d_mono
                is_step = abs(drift) > self.clock_step_threshold_s
                insert_clock_anchor(
                    self.conn,
                    session_id=session_id,
                    boot_id=boot_id,
                    mono_ns=mono_ns,
                    wall_ts=wall_ts,
                    delta_mono_s=d_mono,
                    delta_wall_s=d_wall,
                    drift_s=drift,
                    discontinuity=1 if is_step else 0,
                    reason="clock_step" if is_step else "daemon_resume",
                    commit=False,
                )
                self._last_anchor_mono_ns = mono_ns
            else:
                self._last_anchor_mono_ns = int(last_anchor["mono_ns"])

        self._prev_boot_id = boot_id
        self._prev_mono_ns = mono_ns
        self._prev_wall_ts = wall_ts

    def _check_clock_anchor(self, session_id, boot_id, mono_ns, wall_ts):
        if self._prev_mono_ns is None or self._prev_wall_ts is None:
            self._prev_boot_id = boot_id
            self._prev_mono_ns = mono_ns
            self._prev_wall_ts = wall_ts
            if self._last_anchor_mono_ns is None:
                insert_clock_anchor(
                    self.conn,
                    session_id=session_id,
                    boot_id=boot_id,
                    mono_ns=mono_ns,
                    wall_ts=wall_ts,
                    discontinuity=0,
                    reason="periodic",
                    commit=False,
                )
                self._last_anchor_mono_ns = mono_ns
            return

        if boot_id != self._prev_boot_id:
            insert_clock_anchor(
                self.conn,
                session_id=session_id,
                boot_id=boot_id,
                mono_ns=mono_ns,
                wall_ts=wall_ts,
                delta_mono_s=None,
                delta_wall_s=wall_ts - self._prev_wall_ts,
                drift_s=None,
                discontinuity=1,
                reason="boot_change",
                commit=False,
            )
            self._last_anchor_mono_ns = mono_ns
        else:
            delta_mono_s = (mono_ns - self._prev_mono_ns) / 1e9
            delta_wall_s = wall_ts - self._prev_wall_ts
            drift_s = delta_wall_s - delta_mono_s
            if abs(drift_s) > self.clock_step_threshold_s:
                insert_clock_anchor(
                    self.conn,
                    session_id=session_id,
                    boot_id=boot_id,
                    mono_ns=mono_ns,
                    wall_ts=wall_ts,
                    delta_mono_s=delta_mono_s,
                    delta_wall_s=delta_wall_s,
                    drift_s=drift_s,
                    discontinuity=1,
                    reason="clock_step",
                    commit=False,
                )
                self._last_anchor_mono_ns = mono_ns
            elif (
                self._last_anchor_mono_ns is None
                or (mono_ns - self._last_anchor_mono_ns) >= int(self.anchor_cadence_s * 1e9)
            ):
                insert_clock_anchor(
                    self.conn,
                    session_id=session_id,
                    boot_id=boot_id,
                    mono_ns=mono_ns,
                    wall_ts=wall_ts,
                    delta_mono_s=delta_mono_s,
                    delta_wall_s=delta_wall_s,
                    drift_s=drift_s,
                    discontinuity=0,
                    reason="periodic",
                    commit=False,
                )
                self._last_anchor_mono_ns = mono_ns

        self._prev_boot_id = boot_id
        self._prev_mono_ns = mono_ns
        self._prev_wall_ts = wall_ts

    def _poll_wifi(self, session_id, boot_id, mono_ns, wall_ts):
        if self._last_wifi_mono_ns is not None:
            if (mono_ns - self._last_wifi_mono_ns) < int(self.wifi_cadence_s * 1e9):
                return 0
        self._last_wifi_mono_ns = mono_ns
        self._scan_seq += 1
        source, rows = self.wifi_scanner()
        if not rows:
            self.conn.execute(
                """
                INSERT INTO wifi_scans (
                    session_id, boot_id, mono_ns, wall_ts, status, scan_seq,
                    source, bssid, ssid, mhz, chan, rssi, cipher, vendor
                ) VALUES (?, ?, ?, ?, 'STANDBY', ?, ?, NULL, NULL, NULL, NULL, NULL, NULL, NULL)
                """,
                (session_id, boot_id, mono_ns, wall_ts, self._scan_seq, source or "none"),
            )
            return 1
        for r in rows:
            mhz = r.get("mhz")
            chan = r.get("chan") if r.get("chan") is not None else mhz_to_chan(mhz)
            self.conn.execute(
                """
                INSERT INTO wifi_scans (
                    session_id, boot_id, mono_ns, wall_ts, status, scan_seq,
                    source, bssid, ssid, mhz, chan, rssi, cipher, vendor
                ) VALUES (?, ?, ?, ?, 'LIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    boot_id,
                    mono_ns,
                    wall_ts,
                    self._scan_seq,
                    source or "wpa_ctrl",
                    r.get("bssid"),
                    r.get("ssid"),
                    mhz,
                    chan,
                    r.get("rssi"),
                    r.get("cipher"),
                    r.get("vendor"),
                ),
            )
        return len(rows)

    def _insert_lte_phy(
        self,
        session_id,
        boot_id,
        mono_ns,
        wall_ts,
        status,
        source,
        raw_qc_ts,
        qc_offset,
        rssi=None,
        rssi_ant2=None,
        rsrp=None,
        rsrq=None,
        pci=None,
        earfcn=None,
        raw_json=None,
    ):
        aligned, off, off_status = align_qc_ts(raw_qc_ts, qc_offset)
        self.conn.execute(
            """
            INSERT INTO lte_phy (
                session_id, boot_id, mono_ns, wall_ts, status, source,
                qc_ts, qc_aligned_ts, qc_offset, qc_offset_status,
                rssi, rssi_ant2, rsrp, rsrq, pci, earfcn, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                boot_id,
                mono_ns,
                wall_ts,
                status,
                source,
                raw_qc_ts,
                aligned,
                off,
                off_status,
                rssi,
                rssi_ant2,
                rsrp,
                rsrq,
                pci,
                earfcn,
                raw_json,
            ),
        )

    def _insert_lte_mib(
        self,
        session_id,
        boot_id,
        mono_ns,
        wall_ts,
        status,
        source,
        raw_qc_ts,
        qc_offset,
        facts=None,
    ):
        aligned, off, off_status = align_qc_ts(raw_qc_ts, qc_offset)
        facts_dict = None
        if isinstance(facts, dict):
            facts_dict = facts
        elif isinstance(facts, str) and facts.strip():
            try:
                parsed = json.loads(facts)
                if isinstance(parsed, dict):
                    facts_dict = parsed
            except ValueError:
                facts_dict = None
        dl_bw = facts_dict.get("dl_bw") if facts_dict else None
        phich = facts_dict.get("phich") if facts_dict else None
        facts_json = json.dumps(facts_dict, sort_keys=True) if facts_dict is not None else (
            facts if isinstance(facts, str) else None
        )
        self.conn.execute(
            """
            INSERT INTO lte_mib (
                session_id, boot_id, mono_ns, wall_ts, status, source,
                qc_ts, qc_aligned_ts, qc_offset, qc_offset_status,
                dl_bw, phich, facts_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                boot_id,
                mono_ns,
                wall_ts,
                status,
                source,
                raw_qc_ts,
                aligned,
                off,
                off_status,
                str(dl_bw) if dl_bw is not None else None,
                str(phich) if phich is not None else None,
                facts_json,
            ),
        )

    def _poll_lte(self, session_id, boot_id, mono_ns, wall_ts):
        qc_offset = load_qc_offset(self.decode_state_path)
        n_live = 0

        # 1. Direct DLF rings (0xB112 PHY RSSI)
        for sample in self.dlf_tailer.read_new_phy():
            self._insert_lte_phy(
                session_id=session_id,
                boot_id=boot_id,
                mono_ns=mono_ns,
                wall_ts=wall_ts,
                status="LIVE",
                source="dlf_ring",
                raw_qc_ts=sample["qc_ts"],
                qc_offset=qc_offset,
                rssi=sample["rssi"],
                rssi_ant2=sample["rssi_ant2"],
                rsrp=None,
                rsrq=None,
            )
            n_live += 1

        # 2. Read-only rf.db phy & mib tables
        if self.rf_db_path and os.path.exists(self.rf_db_path):
            try:
                rc = sqlite3.connect(f"file:{self.rf_db_path}?mode=ro", uri=True, timeout=5)
                try:
                    rows = rc.execute(
                        "SELECT rowid, ts, rssi FROM phy WHERE rowid > ? ORDER BY rowid ASC LIMIT 500",
                        (self._last_rfdb_phy_rowid,),
                    ).fetchall()
                    for rowid, ts_val, rssi_val in rows:
                        self._last_rfdb_phy_rowid = int(rowid)
                        self._insert_lte_phy(
                            session_id=session_id,
                            boot_id=boot_id,
                            mono_ns=mono_ns,
                            wall_ts=wall_ts,
                            status="LIVE",
                            source="rf_db",
                            raw_qc_ts=ts_val,
                            qc_offset=qc_offset,
                            rssi=int(rssi_val) if rssi_val is not None else None,
                            rssi_ant2=None,
                            rsrp=None,
                            rsrq=None,
                        )
                        n_live += 1
                except sqlite3.Error:
                    pass
                try:
                    mrows = rc.execute(
                        "SELECT rowid, ts, json FROM mib WHERE rowid > ? ORDER BY rowid ASC LIMIT 200",
                        (self._last_rfdb_mib_rowid,),
                    ).fetchall()
                    for rowid, ts_val, jtxt in mrows:
                        self._last_rfdb_mib_rowid = int(rowid)
                        self._insert_lte_mib(
                            session_id=session_id,
                            boot_id=boot_id,
                            mono_ns=mono_ns,
                            wall_ts=wall_ts,
                            status="LIVE",
                            source="rf_db",
                            raw_qc_ts=ts_val,
                            qc_offset=qc_offset,
                            facts=jtxt,
                        )
                        n_live += 1
                except sqlite3.Error:
                    pass
                rc.close()
            except sqlite3.Error:
                pass

        # 3. /data/local/modem.jsonl
        for rec in self.modem_tailer.read_new():
            rtype = rec.get("type")
            if rtype == "phy":
                raw_qts = rec.get("t_last")
                self._insert_lte_phy(
                    session_id=session_id,
                    boot_id=boot_id,
                    mono_ns=mono_ns,
                    wall_ts=wall_ts,
                    status="LIVE",
                    source="modem_jsonl",
                    raw_qc_ts=raw_qts,
                    qc_offset=qc_offset,
                    rssi=rec.get("last"),
                    rssi_ant2=rec.get("median2"),
                    rsrp=rec.get("rsrp"),
                    rsrq=rec.get("rsrq"),
                    raw_json=json.dumps(rec, sort_keys=True),
                )
                n_live += 1
            elif rtype == "snapshot":
                serving = rec.get("serving") or []
                pci = serving[0].get("pci") if serving and isinstance(serving[0], dict) else None
                earfcn = serving[0].get("earfcn") if serving and isinstance(serving[0], dict) else None

                phy_new = rec.get("phy_new")
                phy_db = rec.get("phy_db")
                if isinstance(phy_new, dict) and phy_new.get("last") is not None:
                    raw_qts = phy_new.get("t_last")
                    if raw_qts is None or raw_qts not in self._seen_modem_phy_ts:
                        if raw_qts is not None:
                            self._seen_modem_phy_ts.add(raw_qts)
                        self._insert_lte_phy(
                            session_id=session_id,
                            boot_id=boot_id,
                            mono_ns=mono_ns,
                            wall_ts=wall_ts,
                            status="LIVE",
                            source="modem_jsonl",
                            raw_qc_ts=raw_qts,
                            qc_offset=qc_offset,
                            rssi=phy_new.get("last"),
                            rssi_ant2=phy_new.get("last2"),
                            rsrp=rec.get("rsrp"),
                            rsrq=rec.get("rsrq"),
                            pci=pci,
                            earfcn=earfcn,
                            raw_json=json.dumps(phy_new, sort_keys=True),
                        )
                        n_live += 1
                elif isinstance(phy_db, dict) and phy_db.get("rssi") is not None:
                    raw_qts = phy_db.get("ts")
                    if raw_qts is None or raw_qts not in self._seen_modem_phy_ts:
                        if raw_qts is not None:
                            self._seen_modem_phy_ts.add(raw_qts)
                        self._insert_lte_phy(
                            session_id=session_id,
                            boot_id=boot_id,
                            mono_ns=mono_ns,
                            wall_ts=wall_ts,
                            status="LIVE",
                            source="modem_jsonl",
                            raw_qc_ts=raw_qts,
                            qc_offset=qc_offset,
                            rssi=phy_db.get("rssi"),
                            rssi_ant2=None,
                            rsrp=rec.get("rsrp"),
                            rsrq=rec.get("rsrq"),
                            pci=pci,
                            earfcn=earfcn,
                            raw_json=json.dumps(phy_db, sort_keys=True),
                        )
                        n_live += 1

                mib = rec.get("mib")
                if isinstance(mib, dict) and mib.get("ts") is not None:
                    mts = mib.get("ts")
                    if mts not in self._seen_modem_mib_ts:
                        self._seen_modem_mib_ts.add(mts)
                        self._insert_lte_mib(
                            session_id=session_id,
                            boot_id=boot_id,
                            mono_ns=mono_ns,
                            wall_ts=wall_ts,
                            status="LIVE",
                            source="modem_jsonl",
                            raw_qc_ts=mts,
                            qc_offset=qc_offset,
                            facts=mib.get("facts"),
                        )
                        n_live += 1

        if n_live > 0:
            self._last_lte_live_mono_ns = mono_ns
        else:
            need_standby = (
                self._last_lte_live_mono_ns is None
                and self._last_lte_standby_mono_ns is None
            ) or (
                self._last_lte_standby_mono_ns is not None
                and (mono_ns - self._last_lte_standby_mono_ns) >= int(self.standby_cadence_s * 1e9)
                and (
                    self._last_lte_live_mono_ns is None
                    or (mono_ns - self._last_lte_live_mono_ns) >= int(self.standby_cadence_s * 1e9)
                )
            )
            if need_standby:
                self._insert_lte_phy(
                    session_id=session_id,
                    boot_id=boot_id,
                    mono_ns=mono_ns,
                    wall_ts=wall_ts,
                    status="STANDBY",
                    source="none",
                    raw_qc_ts=None,
                    qc_offset=qc_offset,
                )
                self._last_lte_standby_mono_ns = mono_ns
        return n_live

    def _poll_gnss(self, session_id, boot_id, mono_ns, wall_ts):
        count = 0
        for rec in self.gnss_tailer.read_new():
            rtype = rec.get("type")
            if rtype == "init":
                continue
            if rtype == "fix" or rec.get("fix") == 1:
                status = "LIVE"
            else:
                status = "NO_FIX"
            self.conn.execute(
                """
                INSERT INTO gnss_obs (
                    session_id, boot_id, mono_ns, wall_ts, status,
                    source_ts, provider, lat, lon, alt_m,
                    speed_mps, accuracy_m, sats, cn0, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    boot_id,
                    mono_ns,
                    wall_ts,
                    status,
                    rec.get("ts"),
                    rec.get("provider"),
                    rec.get("lat") if status == "LIVE" else None,
                    rec.get("lon") if status == "LIVE" else None,
                    rec.get("alt_m") if status == "LIVE" else None,
                    rec.get("speed_mps") if status == "LIVE" else None,
                    rec.get("accuracy_m") if status == "LIVE" else None,
                    rec.get("sats") if status == "LIVE" else None,
                    rec.get("cn0") if status == "LIVE" else None,
                    json.dumps(rec, sort_keys=True),
                ),
            )
            count += 1
        if count > 0:
            self._last_gnss_obs_mono_ns = mono_ns
        else:
            need_standby = (
                self._last_gnss_obs_mono_ns is None
                and self._last_gnss_standby_mono_ns is None
            ) or (
                self._last_gnss_standby_mono_ns is not None
                and (mono_ns - self._last_gnss_standby_mono_ns) >= int(self.standby_cadence_s * 1e9)
                and (
                    self._last_gnss_obs_mono_ns is None
                    or (mono_ns - self._last_gnss_obs_mono_ns) >= int(self.standby_cadence_s * 1e9)
                )
            )
            if need_standby:
                self.conn.execute(
                    """
                    INSERT INTO gnss_obs (
                        session_id, boot_id, mono_ns, wall_ts, status,
                        source_ts, provider, lat, lon, alt_m,
                        speed_mps, accuracy_m, sats, cn0, raw_json
                    ) VALUES (?, ?, ?, ?, 'STANDBY', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL)
                    """,
                    (session_id, boot_id, mono_ns, wall_ts),
                )
                self._last_gnss_standby_mono_ns = mono_ns
        return count

    def _poll_imu(self, session_id, boot_id, mono_ns, wall_ts):
        count = 0
        for rec in self.sensors_tailer.read_new():
            if rec.get("type") != "sensor_tick":
                continue

            def _ch(name):
                d = rec.get(name)
                if not isinstance(d, dict):
                    return None, None, None
                return d.get("n"), d.get("max_abs"), d.get("last")

            an, am, al = _ch("accel")
            gn, gm, gl = _ch("gyro")
            ln, lm, ll = _ch("light")
            mn, mm, ml = _ch("mag")
            pn, pm, pl = _ch("prox")

            self.conn.execute(
                """
                INSERT INTO imu_ticks (
                    session_id, boot_id, mono_ns, wall_ts, status, source_ts,
                    accel_n, accel_max_abs, accel_last,
                    gyro_n, gyro_max_abs, gyro_last,
                    light_n, light_max_abs, light_last,
                    mag_n, mag_max_abs, mag_last,
                    prox_n, prox_max_abs, prox_last,
                    raw_json
                ) VALUES (?, ?, ?, ?, 'LIVE', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    boot_id,
                    mono_ns,
                    wall_ts,
                    rec.get("ts"),
                    an, am, al,
                    gn, gm, gl,
                    ln, lm, ll,
                    mn, mm, ml,
                    pn, pm, pl,
                    json.dumps(rec, sort_keys=True),
                ),
            )
            count += 1
        if count > 0:
            self._last_imu_obs_mono_ns = mono_ns
        else:
            need_standby = (
                self._last_imu_obs_mono_ns is None
                and self._last_imu_standby_mono_ns is None
            ) or (
                self._last_imu_standby_mono_ns is not None
                and (mono_ns - self._last_imu_standby_mono_ns) >= int(self.standby_cadence_s * 1e9)
                and (
                    self._last_imu_obs_mono_ns is None
                    or (mono_ns - self._last_imu_obs_mono_ns) >= int(self.standby_cadence_s * 1e9)
                )
            )
            if need_standby:
                self.conn.execute(
                    """
                    INSERT INTO imu_ticks (
                        session_id, boot_id, mono_ns, wall_ts, status, source_ts,
                        accel_n, accel_max_abs, accel_last,
                        gyro_n, gyro_max_abs, gyro_last,
                        light_n, light_max_abs, light_last,
                        mag_n, mag_max_abs, mag_last,
                        prox_n, prox_max_abs, prox_last,
                        raw_json
                    ) VALUES (?, ?, ?, ?, 'STANDBY', NULL,
                              NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL,
                              NULL, NULL, NULL, NULL, NULL, NULL, NULL)
                    """,
                    (session_id, boot_id, mono_ns, wall_ts),
                )
                self._last_imu_standby_mono_ns = mono_ns
        return count

    def run_once(self):
        """Execute one capture tick. Returns active session_id or None if idle."""
        active = get_active_session(self.conn)
        if active is None:
            self._active_session_id = None
            return None

        session_id = active["session_id"]
        boot_id = get_boot_id(self.boot_id_path)
        mono_ns = int(self.mono_fn())
        wall_ts = float(self.wall_fn())

        if session_id != self._active_session_id:
            self._attach_session(session_id, boot_id, mono_ns, wall_ts)
        else:
            self._check_clock_anchor(session_id, boot_id, mono_ns, wall_ts)

        self._poll_wifi(session_id, boot_id, mono_ns, wall_ts)
        self._poll_lte(session_id, boot_id, mono_ns, wall_ts)
        self._poll_gnss(session_id, boot_id, mono_ns, wall_ts)
        self._poll_imu(session_id, boot_id, mono_ns, wall_ts)

        self.conn.commit()
        return session_id


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Ghost Deck Lab session capture daemon")
    p.add_argument("--db", default=os.environ.get("DECK_LAB_DB", DEFAULT_LAB_DB))
    p.add_argument("--lock", default=DEFAULT_LOCK_PATH)
    p.add_argument("--decode-state", default=DEFAULT_DECODE_STATE)
    p.add_argument("--rf-db", default=DEFAULT_RF_DB)
    p.add_argument("--modem-jsonl", default=DEFAULT_MODEM_JSONL)
    p.add_argument("--gnss-jsonl", default=DEFAULT_GNSS_JSONL)
    p.add_argument("--sensors-jsonl", default=DEFAULT_SENSORS_JSONL)
    p.add_argument("--wifi-cadence", type=float, default=WIFI_CADENCE_S)
    p.add_argument("--anchor-cadence", type=float, default=ANCHOR_CADENCE_S)
    p.add_argument("--once", action="store_true", help="Run a single capture tick and exit")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    lock_fh = acquire_lock(args.lock)
    if lock_fh is None:
        print(f"[lab_capture] another instance holds {args.lock} — exiting", flush=True)
        return 0

    daemon = CaptureDaemon(
        db_path=args.db,
        decode_state_path=args.decode_state,
        rf_db_path=args.rf_db,
        modem_jsonl=args.modem_jsonl,
        gnss_jsonl=args.gnss_jsonl,
        sensors_jsonl=args.sensors_jsonl,
        wifi_cadence_s=args.wifi_cadence,
        anchor_cadence_s=args.anchor_cadence,
        tail_from_end=not args.once,
    )
    print(f"[lab_capture] start pid={os.getpid()} db={args.db}", flush=True)
    try:
        if args.once:
            daemon.run_once()
            return 0
        while True:
            t0 = time.monotonic()
            try:
                daemon.run_once()
            except Exception as exc:
                print(f"[lab_capture] tick error: {exc!r}", flush=True)
            dt = time.monotonic() - t0
            time.sleep(max(0.1, TICK_SLEEP_S - dt))
    finally:
        daemon.close()
        lock_fh.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
