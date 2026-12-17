#!/usr/bin/env python3
"""passive_audit.py — Read-only hardware capability auditor for TB-X704V ghost-deck.

Probes all five RF & spatial sensing subsystems passively without stopping
supervised production daemons, without opening /dev/diag, without writing to
Wi-Fi con_mode sysfs, and without making any network requests:

  1. Wi-Fi (wpa_supplicant SIGNAL_POLL/STATUS/SCAN_RESULTS, nl80211 802.11mc RTT,
            con_mode sysfs permissions)
  2. BLE (dumpsys bluetooth_manager, /sys/class/bluetooth, hciconfig, kernel config)
  3. LTE DIAG (ring files, lte_state.json, /dev/diag stat + /proc/*/fd holders,
               kernel config — NEVER opens /dev/diag)
  4. GNSS (dumpsys location, GPS HAL library links / libloc_stub.so detection,
           passive device node existence checks)
  5. SLPI / QMI IMU (/proc/bus/input/devices, /sys/bus/iio/devices, kernel config,
                     dumpsys sensorservice, HAL libraries & processes)

Outputs:
  - deck/lab/rf_capabilities.json (atomic write, schema-valid, ZERO-MOCK)
  - deck/lab/data/audit_<YYYYMMDD_HHMMSS>/raw_*.txt (raw evidence logs)

Zero external dependencies (Python 3.10+ stdlib only, offline-first).
"""

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import glob
import gzip
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

_AUDIT_DIR = os.path.dirname(os.path.abspath(__file__))
_LAB_DIR = os.path.dirname(_AUDIT_DIR)
if _LAB_DIR not in sys.path:
    sys.path.insert(0, _LAB_DIR)

import lab_guard  # noqa: E402


SCHEMA_VERSION = "1.0.0"
VALID_VERDICTS = ("LIVE", "STANDBY", "UNAVAILABLE")


@dataclass
class AuditEnv:
    """Configurable system paths and command runner for live execution or testing."""

    proc_root: str = "/proc"
    proc_config_gz: str = "/proc/config.gz"
    input_devices_path: str = "/proc/bus/input/devices"
    iio_devices_dir: str = "/sys/bus/iio/devices"
    bt_sysfs_dir: str = "/sys/class/bluetooth"
    wpa_socket: str = "/data/misc/wifi/sockets/wlan0"
    con_mode_paths: Tuple[str, ...] = (
        "/sys/module/wlan/parameters/con_mode",
        "/sys/module/prima/parameters/con_mode",
    )
    dev_diag_path: str = "/dev/diag"
    lte_state_path: str = "/data/adb/edge-core/lte_state.json"
    ring_dirs: Tuple[str, ...] = (
        "/root/deck/lte/ring",
        "/root/deck/lte/usb_ring",
    )
    rf_sidecar_path: str = "/data/local/tmp/rf_state.json"
    gps_hal_candidates: Tuple[str, ...] = (
        "/vendor/lib64/hw/gps.default.so",
        "/vendor/lib/hw/gps.default.so",
        "/system/vendor/lib64/hw/gps.default.so",
        "/system/vendor/lib/hw/gps.default.so",
        "/system/lib64/hw/gps.default.so",
        "/system/lib/hw/gps.default.so",
        "/vendor/lib64/libloc_pla.so",
        "/vendor/lib64/libloc_stub.so",
        "/system/vendor/lib64/libloc_stub.so",
    )
    gnss_node_paths: Tuple[str, ...] = (
        "/dev/gss",
        "/data/misc/location/qmux_gps",
    )
    sensor_hal_globs: Tuple[str, ...] = (
        "/vendor/lib64/hw/sensors.*.so",
        "/vendor/lib/hw/sensors.*.so",
        "/system/vendor/lib64/hw/sensors.*.so",
        "/vendor/lib64/libsensor1.so",
        "/system/vendor/lib64/libsensor1.so",
    )
    run_cmd: Optional[Callable[[Sequence[str], int], Tuple[int, str, str]]] = None
    wpa_query: Optional[Callable[[str, str], Tuple[bool, str]]] = None
    extra_env: Dict[str, str] = field(default_factory=dict)


def _default_run_cmd(cmd: Sequence[str], timeout: int = 10) -> Tuple[int, str, str]:
    """Run a local binary passively without shell expansion or network access."""
    exe = cmd[0]
    if not os.path.isabs(exe):
        resolved = shutil.which(exe)
        if not resolved:
            for prefix in ("/system/bin", "/usr/sbin", "/sbin", "/usr/bin", "/bin"):
                cand = os.path.join(prefix, exe)
                if os.path.isfile(cand) and os.access(cand, os.X_OK):
                    resolved = cand
                    break
        if not resolved:
            return 127, "", f"binary not found: {exe}"
        cmd = [resolved, *cmd[1:]]
    elif not os.path.exists(exe):
        return 127, "", f"binary not found: {exe}"

    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except OSError as exc:
        return 126, "", str(exc)


def _exec(env: AuditEnv, cmd: Sequence[str], timeout: int = 10) -> Tuple[int, str, str]:
    runner = env.run_cmd or _default_run_cmd
    return runner(cmd, timeout)


def _default_wpa_query(sock_path: str, command: str) -> Tuple[bool, str]:
    """Send a strictly read-only command to wpa_supplicant Unix DGRAM socket."""
    if not os.path.exists(sock_path):
        return False, f"socket_not_found:{sock_path}"
    sock_dir = os.path.dirname(sock_path)
    tmp_sock = os.path.join(sock_dir, f"wpc_audit_{os.getpid()}_{int(time.time() * 1000) % 100000}")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        try:
            os.unlink(tmp_sock)
        except OSError:
            pass
        s.bind(tmp_sock)
        os.chmod(tmp_sock, 0o666)
        s.connect(sock_path)
        s.sendall(command.encode("ascii"))
        s.settimeout(3.0)
        chunks: List[str] = []
        while True:
            try:
                data = s.recv(4096)
            except socket.timeout:
                break
            if not data:
                break
            chunks.append(data.decode("utf-8", "replace"))
            if len(data) < 4096:
                break
        resp = "".join(chunks).strip()
        if not resp:
            return False, "empty_response"
        if resp.startswith("FAIL") or resp == "UNKNOWN COMMAND":
            return False, resp
        return True, resp
    except OSError as exc:
        return False, f"os_error:{exc}"
    finally:
        s.close()
        try:
            os.unlink(tmp_sock)
        except OSError:
            pass


def _wpa(env: AuditEnv, command: str) -> Tuple[bool, str]:
    fn = env.wpa_query or _default_wpa_query
    return fn(env.wpa_socket, command)


def read_kernel_config(env: AuditEnv) -> Tuple[bool, Dict[str, str], str]:
    """Read /proc/config.gz passively and return {CONFIG_*: value}."""
    if not os.path.isfile(env.proc_config_gz):
        return False, {}, f"missing:{env.proc_config_gz}"
    try:
        with gzip.open(env.proc_config_gz, "rt", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        return False, {}, f"read_error:{exc}"

    cfg: Dict[str, str] = {}
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("CONFIG_") and "=" in s:
            k, v = s.split("=", 1)
            cfg[k] = v.strip()
        elif s.startswith("# CONFIG_") and s.endswith(" is not set"):
            k = s[2:].split(" ", 1)[0]
            cfg[k] = "n"
    return True, cfg, f"loaded:{len(cfg)}_entries"


def collect_host_info(env: AuditEnv, cfg_present: bool) -> Tuple[Dict[str, Any], str]:
    u = os.uname()
    rc_m, model_out, _ = _exec(env, ["getprop", "ro.product.model"], 5)
    rc_a, android_out, _ = _exec(env, ["getprop", "ro.build.version.release"], 5)
    rc_b, build_out, _ = _exec(env, ["getprop", "ro.build.display.id"], 5)
    info = {
        "sysname": u.sysname,
        "nodename": u.nodename,
        "kernel_release": u.release,
        "kernel_version": u.version,
        "machine": u.machine,
        "device_model": model_out.strip() if rc_m == 0 and model_out.strip() else None,
        "android_release": android_out.strip() if rc_a == 0 and android_out.strip() else None,
        "build_id": build_out.strip() if rc_b == 0 and build_out.strip() else None,
        "proc_config_gz_present": cfg_present,
    }
    raw = json.dumps(info, indent=2, sort_keys=True)
    return info, raw


def _parse_kv_lines(text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _int_or_none(val: Optional[str]) -> Optional[int]:
    if val is None:
        return None
    try:
        return int(val)
    except ValueError:
        return None


def audit_wifi(env: AuditEnv) -> Tuple[Dict[str, Any], str]:
    """Passively audit Wi-Fi: wpa_supplicant SIGNAL_POLL/STATUS/SCAN_RESULTS, nl80211 RTT, con_mode."""
    raw_sections: List[str] = []

    # 1. wpa_supplicant SIGNAL_POLL
    ok_sp, sp_out = _wpa(env, "SIGNAL_POLL")
    raw_sections.append(f"=== wpa_supplicant SIGNAL_POLL (ok={ok_sp}) ===\n{sp_out}")
    if ok_sp:
        kv = _parse_kv_lines(sp_out)
        rssi = _int_or_none(kv.get("RSSI"))
        freq = _int_or_none(kv.get("FREQUENCY"))
        linkspeed = _int_or_none(kv.get("LINKSPEED"))
        noise = _int_or_none(kv.get("NOISE"))
        avg_rssi = _int_or_none(kv.get("AVG_RSSI"))
        if rssi is not None or freq is not None:
            sig_poll = {
                "verdict": "LIVE",
                "reason": "wpa_supplicant_signal_poll_live",
                "data": {
                    "rssi_dbm": rssi,
                    "avg_rssi_dbm": avg_rssi,
                    "frequency_mhz": freq,
                    "linkspeed_mbps": linkspeed,
                    "noise_dbm": noise,
                },
            }
        else:
            sig_poll = {
                "verdict": "STANDBY",
                "reason": "wpa_supplicant_signal_poll_no_association_metrics",
                "data": {"raw_keys": sorted(kv.keys())},
            }
    else:
        verdict = "STANDBY" if sp_out.startswith("FAIL") else "UNAVAILABLE"
        sig_poll = {
            "verdict": verdict,
            "reason": f"wpa_signal_poll_failed:{sp_out}",
            "data": {},
        }

    # 2. wpa_supplicant STATUS
    ok_st, st_out = _wpa(env, "STATUS")
    raw_sections.append(f"=== wpa_supplicant STATUS (ok={ok_st}) ===\n{st_out}")
    if ok_st:
        kv = _parse_kv_lines(st_out)
        wpa_state = kv.get("wpa_state")
        status_verdict = "LIVE" if wpa_state == "COMPLETED" else "STANDBY"
        status_reason = (
            f"wpa_state_{wpa_state.lower()}" if wpa_state else "wpa_status_returned_without_state"
        )
        status_res = {
            "verdict": status_verdict,
            "reason": status_reason,
            "data": {
                "wpa_state": wpa_state,
                "ssid": kv.get("ssid"),
                "bssid": kv.get("bssid"),
                "freq_mhz": _int_or_none(kv.get("freq")),
                "key_mgmt": kv.get("key_mgmt"),
            },
        }
    else:
        status_res = {
            "verdict": "UNAVAILABLE",
            "reason": f"wpa_status_failed:{st_out}",
            "data": {},
        }

    # 3. wpa_supplicant SCAN_RESULTS (read-only cached results, no active SCAN)
    ok_sc, sc_out = _wpa(env, "SCAN_RESULTS")
    raw_sections.append(f"=== wpa_supplicant SCAN_RESULTS (ok={ok_sc}) ===\n{sc_out}")
    if ok_sc:
        lines = [ln for ln in sc_out.splitlines() if ln.strip()]
        rows = lines[1:] if lines and lines[0].lower().startswith("bssid") else lines
        bss_count = 0
        seen_24 = False
        seen_5 = False
        for row in rows:
            parts = row.split("\t")
            if len(parts) < 3:
                parts = row.split()
            if len(parts) < 3 or ":" not in parts[0]:
                continue
            bss_count += 1
            mhz = _int_or_none(parts[1])
            if mhz is not None:
                if mhz < 2500:
                    seen_24 = True
                elif mhz >= 5000:
                    seen_5 = True
        scan_res = {
            "verdict": "LIVE" if bss_count > 0 else "STANDBY",
            "reason": (
                f"scan_results_live:{bss_count}_bss"
                if bss_count > 0
                else "scan_results_empty_quiet_rf_or_unscanned"
            ),
            "data": {
                "bss_count": bss_count,
                "band_2_4ghz_seen": seen_24,
                "band_5ghz_seen": seen_5,
            },
        }
    else:
        scan_res = {
            "verdict": "UNAVAILABLE",
            "reason": f"wpa_scan_results_failed:{sc_out}",
            "data": {"bss_count": 0, "band_2_4ghz_seen": False, "band_5ghz_seen": False},
        }

    # 4. nl80211 / 802.11mc RTT check (iw list + iw dev + dumpsys wifirtt)
    rc_iw, iw_out, iw_err = _exec(env, ["iw", "list"], 10)
    rc_iwdev, iwdev_out, iwdev_err = _exec(env, ["iw", "dev"], 5)
    rc_rtt, rtt_out, rtt_err = _exec(env, ["dumpsys", "wifirtt"], 8)
    raw_sections.append(f"=== iw list (rc={rc_iw}) ===\n{iw_out}\n{iw_err}")
    raw_sections.append(f"=== iw dev (rc={rc_iwdev}) ===\n{iwdev_out}\n{iwdev_err}")
    raw_sections.append(f"=== dumpsys wifirtt (rc={rc_rtt}) ===\n{rtt_out}\n{rtt_err}")

    iface_modes: List[str] = []
    if rc_iw == 0 and iw_out:
        in_modes = False
        for ln in iw_out.splitlines():
            s = ln.strip()
            if s.startswith("Supported interface modes:"):
                in_modes = True
                continue
            if in_modes:
                if s.startswith("* "):
                    iface_modes.append(s[2:].strip())
                elif s and not s.startswith("*"):
                    in_modes = False

    iw_lower = iw_out.lower() if rc_iw == 0 else ""
    ftm_initiator = "ftm_initiator" in iw_lower or "ftm initiator" in iw_lower
    ftm_responder = "ftm_responder" in iw_lower or "ftm responder" in iw_lower
    rtt_service_available = (
        rc_rtt == 0
        and bool(rtt_out.strip())
        and "can't find service" not in rtt_out.lower()
        and ("isavailable: true" in rtt_out.lower() or "misenabled: true" in rtt_out.lower())
    )

    if ftm_initiator or ftm_responder or rtt_service_available:
        rtt_verdict = "LIVE"
        rtt_reason = "nl80211_ftm_or_wifirtt_supported"
    elif rc_iw == 0:
        rtt_verdict = "UNAVAILABLE"
        rtt_reason = "nl80211_ftm_80211mc_not_advertised"
    elif rc_rtt == 0 and "can't find service" not in rtt_out.lower():
        rtt_verdict = "STANDBY"
        rtt_reason = "iw_missing_wifirtt_service_not_available"
    else:
        rtt_verdict = "UNAVAILABLE"
        rtt_reason = f"iw_unavailable_rc_{rc_iw}"

    rtt_res = {
        "verdict": rtt_verdict,
        "reason": rtt_reason,
        "data": {
            "iw_available": rc_iw == 0,
            "ftm_initiator": ftm_initiator,
            "ftm_responder": ftm_responder,
            "wifirtt_service_available": rtt_service_available,
            "supported_interface_modes": sorted(set(iface_modes)),
            "monitor_mode_advertised": "monitor" in iface_modes,
        },
    }

    # 5. con_mode sysfs permissions (STRICTLY READ-ONLY)
    con_mode_res: Dict[str, Any] = {
        "verdict": "UNAVAILABLE",
        "reason": "con_mode_sysfs_not_found",
        "data": {
            "path": None,
            "exists": False,
            "mode_octal": None,
            "uid": None,
            "gid": None,
            "writable_by_current_uid": False,
            "current_value": None,
        },
    }
    con_raw_lines: List[str] = []
    for cpath in env.con_mode_paths:
        if os.path.exists(cpath):
            try:
                st = os.stat(cpath)
                mode_oct = oct(stat.S_IMODE(st.st_mode))
                writable = os.access(cpath, os.W_OK)
                with open(cpath, "r", encoding="utf-8", errors="replace") as fh:
                    cur_val_str = fh.read().strip()
                cur_val = _int_or_none(cur_val_str)
                con_mode_res = {
                    "verdict": "LIVE",
                    "reason": (
                        "con_mode_sysfs_readable_and_writable"
                        if writable
                        else "con_mode_sysfs_readable_readonly_for_uid"
                    ),
                    "data": {
                        "path": cpath,
                        "exists": True,
                        "mode_octal": mode_oct,
                        "uid": st.st_uid,
                        "gid": st.st_gid,
                        "writable_by_current_uid": writable,
                        "current_value": cur_val if cur_val is not None else cur_val_str,
                    },
                }
                con_raw_lines.append(
                    f"{cpath}: mode={mode_oct} uid={st.st_uid} gid={st.st_gid} "
                    f"writable={writable} value={cur_val_str!r}"
                )
                break
            except OSError as exc:
                con_raw_lines.append(f"{cpath}: stat_or_read_error={exc}")
                con_mode_res = {
                    "verdict": "STANDBY",
                    "reason": f"con_mode_sysfs_unreadable:{exc}",
                    "data": {
                        "path": cpath,
                        "exists": True,
                        "mode_octal": None,
                        "uid": None,
                        "gid": None,
                        "writable_by_current_uid": False,
                        "current_value": None,
                    },
                }
                break
        else:
            con_raw_lines.append(f"{cpath}: missing")
    raw_sections.append("=== con_mode sysfs (read-only) ===\n" + "\n".join(con_raw_lines))

    # Overall Wi-Fi verdict
    sub_verdicts = [sig_poll["verdict"], status_res["verdict"], scan_res["verdict"]]
    if "LIVE" in sub_verdicts:
        overall_v = "LIVE"
        overall_r = "wpa_supplicant_passive_queries_live"
    elif "STANDBY" in sub_verdicts or con_mode_res["verdict"] == "LIVE" or rc_iw == 0:
        overall_v = "STANDBY"
        overall_r = "wifi_interface_present_without_active_wpa_telemetry"
    else:
        overall_v = "UNAVAILABLE"
        overall_r = "wpa_supplicant_and_wifi_sysfs_unavailable"

    result = {
        "verdict": overall_v,
        "reason": overall_r,
        "signal_poll": sig_poll,
        "status": status_res,
        "scan_results": scan_res,
        "rtt_80211mc": rtt_res,
        "con_mode": con_mode_res,
    }
    return result, "\n\n".join(raw_sections)


def audit_ble(env: AuditEnv, kcfg: Dict[str, str]) -> Tuple[Dict[str, Any], str]:
    """Passively audit BLE capabilities via dumpsys, sysfs, hciconfig, and kernel config."""
    raw_sections: List[str] = []

    rc_bt, bt_out, bt_err = _exec(env, ["dumpsys", "bluetooth_manager"], 10)
    raw_sections.append(f"=== dumpsys bluetooth_manager (rc={rc_bt}) ===\n{bt_out}\n{bt_err}")

    rc_hci, hci_out, hci_err = _exec(env, ["hciconfig", "-a"], 5)
    raw_sections.append(f"=== hciconfig -a (rc={rc_hci}) ===\n{hci_out}\n{hci_err}")

    sysfs_adapters: List[str] = []
    if os.path.isdir(env.bt_sysfs_dir):
        try:
            sysfs_adapters = sorted(os.listdir(env.bt_sysfs_dir))
        except OSError:
            pass
    raw_sections.append(f"=== {env.bt_sysfs_dir} ===\n{sysfs_adapters}")

    bt_cfg = {
        k: kcfg[k]
        for k in ("CONFIG_BT", "CONFIG_BT_LE", "CONFIG_BT_HCIUART", "CONFIG_MSM_BT_POWER")
        if k in kcfg
    }
    raw_sections.append(f"=== kernel BT config ===\n{json.dumps(bt_cfg, sort_keys=True)}")

    sidecar_ble = None
    if os.path.isfile(env.rf_sidecar_path):
        try:
            with open(env.rf_sidecar_path, "r", encoding="utf-8") as fh:
                sc = json.load(fh)
            sidecar_ble = sc.get("ble")
        except Exception:
            pass

    bt_lower = bt_out.lower() if rc_bt == 0 else ""
    service_present = rc_bt == 0 and bool(bt_out.strip()) and "can't find service" not in bt_lower
    adapter_enabled = bool(re.search(r"\benabled\s*:\s*true\b", bt_lower))
    ble_enabled = bool(re.search(r"\b(?:isbleapponlymode|ble\s*enabled|le\s*enabled)\s*:\s*true\b", bt_lower))
    hci_up = rc_hci == 0 and "up running" in hci_out.lower()

    if adapter_enabled or ble_enabled or hci_up:
        verdict = "LIVE"
        reason = "bluetooth_adapter_enabled_for_ble"
    elif service_present or sysfs_adapters or bt_cfg.get("CONFIG_BT") in ("y", "m"):
        verdict = "STANDBY"
        if service_present and not adapter_enabled:
            reason = "bluetooth_manager_present_adapter_disabled"
        else:
            reason = "bluetooth_kernel_or_sysfs_present_stack_idle"
    else:
        verdict = "UNAVAILABLE"
        reason = "no_bluetooth_service_adapter_or_kernel_config"

    result = {
        "verdict": verdict,
        "reason": reason,
        "data": {
            "bluetooth_manager_service": service_present,
            "adapter_enabled": adapter_enabled,
            "ble_app_only_or_le_enabled": ble_enabled,
            "hci_up": hci_up,
            "sysfs_adapters": sysfs_adapters,
            "kernel_config": bt_cfg,
            "sidecar_ble_present": sidecar_ble is not None,
        },
    }
    return result, "\n\n".join(raw_sections)


def _find_diag_holders(proc_root: str, dev_diag_path: str) -> List[Dict[str, Any]]:
    """Find processes holding /dev/diag by inspecting /proc/<pid>/fd/* symlinks (NEVER opens /dev/diag)."""
    holders: List[Dict[str, Any]] = []
    if not os.path.isdir(proc_root):
        return holders
    target_ap = os.path.abspath(dev_diag_path)
    target_rp = os.path.realpath(dev_diag_path)

    try:
        entries = os.listdir(proc_root)
    except OSError:
        return holders

    for entry in entries:
        if not entry.isdigit():
            continue
        fd_dir = os.path.join(proc_root, entry, "fd")
        if not os.path.isdir(fd_dir):
            continue
        matched = False
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd_name in fds:
            try:
                link = os.readlink(os.path.join(fd_dir, fd_name))
            except OSError:
                continue
            if link in (target_ap, target_rp, "/dev/diag"):
                matched = True
                break
        if matched:
            cmd = ""
            try:
                with open(os.path.join(proc_root, entry, "cmdline"), "rb") as fh:
                    cmd = fh.read().replace(b"\x00", b" ").decode("utf-8", "replace").strip()
            except OSError:
                pass
            holders.append({"pid": int(entry), "cmdline": cmd})
    holders.sort(key=lambda item: item["pid"])
    return holders


def audit_lte_diag(env: AuditEnv, kcfg: Dict[str, str]) -> Tuple[Dict[str, Any], str]:
    """Passively audit LTE DIAG without EVER opening /dev/diag."""
    raw_sections: List[str] = []

    # 1. /dev/diag stat metadata only (NEVER open)
    diag_stat: Dict[str, Any] = {"exists": False, "mode_octal": None, "uid": None, "gid": None}
    if os.path.exists(env.dev_diag_path):
        try:
            st = os.stat(env.dev_diag_path)
            diag_stat = {
                "exists": True,
                "mode_octal": oct(stat.S_IMODE(st.st_mode)),
                "uid": st.st_uid,
                "gid": st.st_gid,
            }
        except OSError as exc:
            diag_stat["error"] = str(exc)
    raw_sections.append(f"=== /dev/diag stat (never opened) ===\n{json.dumps(diag_stat, sort_keys=True)}")

    # 2. Holder processes via /proc/*/fd/*
    holders = _find_diag_holders(env.proc_root, env.dev_diag_path)
    raw_sections.append(f"=== /dev/diag holders ===\n{json.dumps(holders, indent=2)}")

    # 3. Existing ring files
    ring_summary: Dict[str, Any] = {}
    total_ring_files = 0
    total_ring_bytes = 0
    total_zero_byte_files = 0
    for rdir in env.ring_dirs:
        if os.path.isdir(rdir):
            files = []
            dir_bytes = 0
            zero_cnt = 0
            latest_name = None
            latest_mtime = -1.0
            latest_size = None
            try:
                names = sorted(os.listdir(rdir))
            except OSError:
                names = []
            for name in names:
                fp = os.path.join(rdir, name)
                if not os.path.isfile(fp):
                    continue
                try:
                    fst = os.stat(fp)
                except OSError:
                    continue
                files.append(name)
                dir_bytes += fst.st_size
                if fst.st_size == 0:
                    zero_cnt += 1
                if fst.st_mtime > latest_mtime:
                    latest_mtime = fst.st_mtime
                    latest_name = name
                    latest_size = fst.st_size
            total_ring_files += len(files)
            total_ring_bytes += dir_bytes
            total_zero_byte_files += zero_cnt
            ring_summary[rdir] = {
                "exists": True,
                "file_count": len(files),
                "total_bytes": dir_bytes,
                "zero_byte_files": zero_cnt,
                "latest_file": latest_name,
                "latest_size_bytes": latest_size,
            }
        else:
            ring_summary[rdir] = {
                "exists": False,
                "file_count": 0,
                "total_bytes": 0,
                "zero_byte_files": 0,
                "latest_file": None,
                "latest_size_bytes": None,
            }
    raw_sections.append(f"=== ring directories ===\n{json.dumps(ring_summary, indent=2, sort_keys=True)}")

    # 4. lte_state.json (read-only)
    lte_state: Optional[Dict[str, Any]] = None
    lte_state_err: Optional[str] = None
    if os.path.isfile(env.lte_state_path):
        try:
            with open(env.lte_state_path, "r", encoding="utf-8") as fh:
                lte_state = json.load(fh)
        except Exception as exc:
            lte_state_err = str(exc)
    raw_sections.append(
        f"=== {env.lte_state_path} ===\n"
        + (json.dumps(lte_state, indent=2, sort_keys=True) if lte_state is not None else f"absent_or_err:{lte_state_err}")
    )

    # 5. Kernel config flags
    diag_cfg = {
        k: kcfg[k]
        for k in ("CONFIG_DIAG_CHAR", "CONFIG_DIAG_OVER_USB", "CONFIG_DIAGFWD_BRIDGE_CODE")
        if k in kcfg
    }
    raw_sections.append(f"=== kernel DIAG config ===\n{json.dumps(diag_cfg, sort_keys=True)}")

    lte_watch_holding = any("lte_watch.py" in h.get("cmdline", "") for h in holders)
    contention_detected = len(holders) > 1 or (
        len(holders) == 1 and not lte_watch_holding
    )
    state_bytes = lte_state.get("bytes") if isinstance(lte_state, dict) else None
    state_diag_open = bool(lte_state.get("diag_open")) if isinstance(lte_state, dict) else False
    sim_val = lte_state.get("sim") if isinstance(lte_state, dict) else None
    cells_cnt = len(lte_state.get("cells") or []) if isinstance(lte_state, dict) else 0

    if lte_watch_holding or state_diag_open or total_ring_bytes > 0 or (isinstance(state_bytes, int) and state_bytes > 0):
        verdict = "LIVE"
        if sim_val and sim_val != "READY":
            reason = f"lte_diag_capture_live_sim_{str(sim_val).lower()}"
        else:
            reason = "lte_diag_capture_live"
    elif diag_stat["exists"] or diag_cfg.get("CONFIG_DIAG_CHAR") in ("y", "m") or lte_state is not None:
        verdict = "STANDBY"
        reason = "diag_node_or_config_present_without_active_capture"
    else:
        verdict = "UNAVAILABLE"
        reason = "dev_diag_ring_state_and_kernel_config_absent"

    result = {
        "verdict": verdict,
        "reason": reason,
        "data": {
            "dev_diag_opened": False,
            "dev_diag_stat": diag_stat,
            "holders": holders,
            "lte_watch_holding_diag": lte_watch_holding,
            "contention_detected": contention_detected,
            "ring_dirs": ring_summary,
            "total_ring_files": total_ring_files,
            "total_ring_bytes": total_ring_bytes,
            "total_zero_byte_ring_files": total_zero_byte_files,
            "lte_state_present": lte_state is not None,
            "lte_state_status": lte_state.get("status") if isinstance(lte_state, dict) else None,
            "lte_state_decode_state": lte_state.get("state") if isinstance(lte_state, dict) else None,
            "sim_state": sim_val,
            "diag_bytes": state_bytes,
            "decoded_cells_count": cells_cnt,
            "kernel_config": diag_cfg,
        },
    }
    return result, "\n\n".join(raw_sections)


def _inspect_elf_deps(env: AuditEnv, lib_path: str) -> Tuple[List[str], bool]:
    """Passively inspect dynamic library dependencies for a HAL .so file."""
    deps: List[str] = []
    stub_found = "libloc_stub.so" in os.path.basename(lib_path)

    rc, out, _ = _exec(env, ["readelf", "-d", lib_path], 5)
    if rc == 0 and out:
        for m in re.finditer(r"Shared library:\s*\[([^\]]+)\]", out):
            dep = m.group(1)
            deps.append(dep)
            if "libloc_stub" in dep:
                stub_found = True
        return sorted(set(deps)), stub_found

    # Fallback: read raw binary bytes passively to check for libloc_stub / libloc_pla references
    try:
        with open(lib_path, "rb") as fh:
            blob = fh.read(512 * 1024)
        for token in (b"libloc_stub.so", b"libloc_pla.so", b"libgps.utils.so"):
            if token in blob:
                name = token.decode("ascii")
                deps.append(name)
                if "libloc_stub" in name:
                    stub_found = True
    except OSError:
        pass
    return sorted(set(deps)), stub_found


def audit_gnss(env: AuditEnv) -> Tuple[Dict[str, Any], str]:
    """Passively audit GNSS via dumpsys location, GPS HAL library links, and node existence."""
    raw_sections: List[str] = []

    rc_loc, loc_out, loc_err = _exec(env, ["dumpsys", "location"], 15)
    raw_sections.append(f"=== dumpsys location (rc={rc_loc}) ===\n{loc_out}\n{loc_err}")

    hal_files: List[Dict[str, Any]] = []
    libloc_stub_detected = False
    for cand in env.gps_hal_candidates:
        if os.path.exists(cand):
            deps, is_stub = _inspect_elf_deps(env, cand)
            if is_stub:
                libloc_stub_detected = True
            hal_files.append({
                "path": cand,
                "size_bytes": os.path.getsize(cand) if os.path.isfile(cand) else None,
                "needed_libs": deps,
                "links_libloc_stub": is_stub,
            })
    raw_sections.append(f"=== GPS HAL inspection ===\n{json.dumps(hal_files, indent=2)}")

    nodes_present: Dict[str, bool] = {p: os.path.exists(p) for p in env.gnss_node_paths}
    raw_sections.append(f"=== GNSS device nodes ===\n{json.dumps(nodes_present, sort_keys=True)}")

    service_present = (
        rc_loc == 0
        and bool(loc_out.strip())
        and "can't find service" not in loc_out.lower()
    )

    # Parse Last Known Locations (same zero-mock contract as deck/gnss_log.py)
    fixes_found = 0
    in_last_known = False
    for ln in loc_out.splitlines():
        s = ln.strip()
        if s.startswith("Last Known Locations:"):
            in_last_known = True
            continue
        if s.startswith("Last Known Locations Coarse") or s.startswith("Geofences:"):
            in_last_known = False
            continue
        if in_last_known and re.search(r"lat(?:itude)?[:=]\s*-?\d+(?:\.\d+)?", s):
            fixes_found += 1

    if fixes_found > 0:
        verdict = "LIVE"
        reason = f"gnss_last_known_fixes_present:{fixes_found}"
    elif service_present or hal_files:
        verdict = "STANDBY"
        if libloc_stub_detected:
            reason = "gps_hal_links_libloc_stub_zero_fixes"
        elif service_present:
            reason = "location_service_up_zero_fixes"
        else:
            reason = "gps_hal_present_no_location_service_fixes"
    else:
        verdict = "UNAVAILABLE"
        reason = "location_service_hal_and_gnss_nodes_absent"

    result = {
        "verdict": verdict,
        "reason": reason,
        "data": {
            "location_service_present": service_present,
            "last_known_fixes_count": fixes_found,
            "libloc_stub_detected": libloc_stub_detected,
            "hal_libraries": hal_files,
            "device_nodes": nodes_present,
        },
    }
    return result, "\n\n".join(raw_sections)


def audit_slpi_qmi_imu(env: AuditEnv, kcfg: Dict[str, str]) -> Tuple[Dict[str, Any], str]:
    """Passively audit SLPI/QMI IMU, /proc/bus/input/devices, IIO, and kernel config."""
    raw_sections: List[str] = []

    # 1. /proc/bus/input/devices (read-only)
    input_devices: Dict[str, str] = {}
    matched_imu_inputs: Dict[str, str] = {}
    imu_keywords = {
        "accel": ("accel",),
        "gyro": ("gyro",),
        "light": ("light", "als"),
        "mag": ("magn", "compass"),
        "prox": ("prox", "prs"),
    }
    if os.path.isfile(env.input_devices_path):
        try:
            with open(env.input_devices_path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
            raw_sections.append(f"=== {env.input_devices_path} ===\n{text}")
            cur_name = None
            for line in text.splitlines():
                s = line.strip()
                if s.startswith("N: Name="):
                    cur_name = s[8:].strip('"')
                elif s.startswith("H: Handlers=") and cur_name:
                    for tok in s.split("=", 1)[1].split():
                        if tok.startswith("event"):
                            dev_path = "/dev/input/" + tok
                            input_devices[cur_name] = dev_path
                            low = cur_name.lower()
                            for label, keys in imu_keywords.items():
                                if label not in matched_imu_inputs and any(k in low for k in keys):
                                    matched_imu_inputs[label] = dev_path
                            cur_name = None
                            break
        except OSError as exc:
            raw_sections.append(f"=== {env.input_devices_path} ===\nread_error:{exc}")
    else:
        raw_sections.append(f"=== {env.input_devices_path} ===\nmissing")

    # 2. Kernel IIO devices
    iio_devices: List[str] = []
    if os.path.isdir(env.iio_devices_dir):
        try:
            iio_devices = sorted(os.listdir(env.iio_devices_dir))
        except OSError:
            pass
    raw_sections.append(f"=== {env.iio_devices_dir} ===\n{iio_devices}")

    # 3. Kernel config flags
    imu_cfg = {
        k: kcfg[k]
        for k in ("CONFIG_IIO", "CONFIG_MSM_QDSP6_APRV2", "CONFIG_QMI_ENCDEC", "CONFIG_SLPI_SSC")
        if k in kcfg
    }
    raw_sections.append(f"=== kernel IMU/IIO/QMI config ===\n{json.dumps(imu_cfg, sort_keys=True)}")

    # 4. dumpsys sensorservice (SLPI/QMI userspace sensors)
    rc_ss, ss_out, ss_err = _exec(env, ["dumpsys", "sensorservice"], 10)
    raw_sections.append(f"=== dumpsys sensorservice (rc={rc_ss}) ===\n{ss_out}\n{ss_err}")

    ss_present = rc_ss == 0 and bool(ss_out.strip()) and "can't find service" not in ss_out.lower()
    detected_sensors: List[str] = []
    if ss_present:
        ss_lower = ss_out.lower()
        for label, patterns in (
            ("accelerometer", ("accelerometer", "android.sensor.accelerometer")),
            ("gyroscope", ("gyroscope", "android.sensor.gyroscope")),
            ("magnetometer", ("magnetometer", "magnetic_field", "android.sensor.magnetic_field")),
            ("light", ("android.sensor.light", "als")),
            ("proximity", ("android.sensor.proximity", "proximity")),
            ("gravity", ("android.sensor.gravity",)),
            ("rotation_vector", ("android.sensor.rotation_vector",)),
        ):
            if any(p in ss_lower for p in patterns):
                detected_sensors.append(label)

    # 5. HAL libraries and QMI/SLPI sensor daemons
    hal_libs: List[str] = []
    for pattern in env.sensor_hal_globs:
        hal_libs.extend(sorted(glob.glob(pattern)))
    hal_libs = sorted(set(hal_libs))

    sensor_daemons: List[Dict[str, Any]] = []
    if os.path.isdir(env.proc_root):
        try:
            for entry in os.listdir(env.proc_root):
                if not entry.isdigit():
                    continue
                try:
                    with open(os.path.join(env.proc_root, entry, "cmdline"), "rb") as fh:
                        cmd = fh.read().replace(b"\x00", b" ").decode("utf-8", "replace").strip()
                except OSError:
                    continue
                low = cmd.lower()
                if any(tok in low for tok in ("sensors.qcom", "android.hardware.sensors", "sensorservice")):
                    sensor_daemons.append({"pid": int(entry), "cmdline": cmd})
        except OSError:
            pass
    sensor_daemons.sort(key=lambda item: item["pid"])
    raw_sections.append(
        f"=== sensor HALs & daemons ===\nhals={hal_libs}\ndaemons={json.dumps(sensor_daemons)}"
    )

    if detected_sensors or matched_imu_inputs or iio_devices:
        verdict = "LIVE"
        if detected_sensors and not matched_imu_inputs and not iio_devices:
            reason = "slpi_qmi_sensorservice_live_no_kernel_iio_or_input_imu"
        elif matched_imu_inputs:
            reason = "kernel_input_imu_nodes_present"
        else:
            reason = "kernel_iio_sensors_present"
    elif ss_present or hal_libs or sensor_daemons:
        verdict = "STANDBY"
        reason = "sensor_hal_or_service_present_without_imu_list"
    else:
        verdict = "UNAVAILABLE"
        reason = "no_slpi_qmi_sensorservice_input_imu_or_iio_detected"

    result = {
        "verdict": verdict,
        "reason": reason,
        "data": {
            "sensorservice_present": ss_present,
            "slpi_qmi_sensors": detected_sensors,
            "kernel_input_devices_total": len(input_devices),
            "kernel_input_imu_nodes": matched_imu_inputs,
            "kernel_iio_devices": iio_devices,
            "kernel_config": imu_cfg,
            "sensor_hal_libraries": hal_libs,
            "sensor_daemons": sensor_daemons,
        },
    }
    return result, "\n\n".join(raw_sections)


def validate_report_schema(report: Dict[str, Any]) -> None:
    """Validate that the generated rf_capabilities.json meets the required schema."""
    required_top = (
        "schema_version",
        "generated_at",
        "host",
        "policy",
        "daemon_health",
        "capabilities",
        "raw_logs_dir",
    )
    for key in required_top:
        if key not in report:
            raise ValueError(f"Missing required top-level key: {key}")

    policy = report["policy"]
    if policy.get("dev_diag_opened") is not False:
        raise ValueError("Policy violation: dev_diag_opened must be False")
    if policy.get("con_mode_modified") is not False:
        raise ValueError("Policy violation: con_mode_modified must be False")

    caps = report["capabilities"]
    for sub in ("wifi", "ble", "lte_diag", "gnss", "slpi_qmi_imu"):
        if sub not in caps:
            raise ValueError(f"Missing required capability section: {sub}")
        block = caps[sub]
        if block.get("verdict") not in VALID_VERDICTS:
            raise ValueError(f"Invalid verdict in {sub}: {block.get('verdict')!r}")
        if not block.get("reason"):
            raise ValueError(f"Missing reason in {sub}")

    wifi = caps["wifi"]
    for sub_w in ("signal_poll", "status", "scan_results", "rtt_80211mc", "con_mode"):
        if sub_w not in wifi:
            raise ValueError(f"Missing required Wi-Fi sub-capability: {sub_w}")
        if wifi[sub_w].get("verdict") not in VALID_VERDICTS:
            raise ValueError(f"Invalid verdict in wifi.{sub_w}: {wifi[sub_w].get('verdict')!r}")
        if not wifi[sub_w].get("reason"):
            raise ValueError(f"Missing reason in wifi.{sub_w}")


def run_passive_audit(
    output_path: Optional[str] = None,
    data_dir: Optional[str] = None,
    env: Optional[AuditEnv] = None,
) -> Dict[str, Any]:
    """Execute the full passive read-only capability audit and write report + raw logs."""
    audit_env = env or AuditEnv()
    out_file = output_path or os.path.join(_LAB_DIR, "rf_capabilities.json")
    base_data_dir = data_dir or os.path.join(_LAB_DIR, "data")

    # Enforce production write-blocking before touching the filesystem
    out_file = lab_guard.assert_safe_output_path(out_file)
    base_data_dir = lab_guard.assert_safe_output_path(base_data_dir)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    run_log_dir = os.path.join(base_data_dir, f"audit_{stamp}")
    os.makedirs(run_log_dir, exist_ok=True)
    os.makedirs(os.path.dirname(out_file), exist_ok=True)

    # Snapshot supervised production daemons BEFORE audit
    health_before = lab_guard.snapshot_health(
        proc_root=audit_env.proc_root,
        lte_state_path=audit_env.lte_state_path,
    )

    cfg_present, kcfg, cfg_note = read_kernel_config(audit_env)
    host_info, raw_sys = collect_host_info(audit_env, cfg_present)
    wifi_res, raw_wifi = audit_wifi(audit_env)
    ble_res, raw_ble = audit_ble(audit_env, kcfg)
    lte_res, raw_lte = audit_lte_diag(audit_env, kcfg)
    gnss_res, raw_gnss = audit_gnss(audit_env)
    imu_res, raw_imu = audit_slpi_qmi_imu(audit_env, kcfg)

    # Snapshot supervised production daemons AFTER audit
    health_after = lab_guard.snapshot_health(
        proc_root=audit_env.proc_root,
        lte_state_path=audit_env.lte_state_path,
    )
    daemon_health = lab_guard.compare_health(health_before, health_after)

    raw_files = {
        "raw_system.txt": f"config_gz={cfg_note}\n\n{raw_sys}\n",
        "raw_wifi.txt": raw_wifi + "\n",
        "raw_ble.txt": raw_ble + "\n",
        "raw_lte_diag.txt": raw_lte + "\n",
        "raw_gnss.txt": raw_gnss + "\n",
        "raw_imu.txt": raw_imu + "\n",
        "daemon_health.json": json.dumps(daemon_health, indent=2, sort_keys=True) + "\n",
    }
    for fname, content in raw_files.items():
        fpath = lab_guard.assert_safe_output_path(os.path.join(run_log_dir, fname))
        with open(fpath, "w", encoding="utf-8") as fh:
            fh.write(content)

    report: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "host": host_info,
        "policy": {
            "zero_mock": True,
            "offline_first": True,
            "passive_read_only": True,
            "dev_diag_opened": False,
            "con_mode_modified": False,
        },
        "daemon_health": daemon_health,
        "capabilities": {
            "wifi": wifi_res,
            "ble": ble_res,
            "lte_diag": lte_res,
            "gnss": gnss_res,
            "slpi_qmi_imu": imu_res,
        },
        "raw_logs_dir": run_log_dir,
    }
    validate_report_schema(report)

    tmp_out = out_file + ".tmp"
    lab_guard.assert_safe_output_path(tmp_out)
    with open(tmp_out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp_out, out_file)

    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run a passive, read-only RF & sensor capability audit and write rf_capabilities.json."
    )
    parser.add_argument(
        "--output",
        default=os.path.join(_LAB_DIR, "rf_capabilities.json"),
        help="Path for capability report JSON (default: deck/lab/rf_capabilities.json)",
    )
    parser.add_argument(
        "--data-dir",
        default=os.path.join(_LAB_DIR, "data"),
        help="Directory for timestamped raw evidence logs (default: deck/lab/data)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the full capability report JSON to stdout",
    )
    args = parser.parse_args(argv)

    try:
        report = run_passive_audit(output_path=args.output, data_dir=args.data_dir)
    except lab_guard.LabGuardError as exc:
        sys.stderr.write(f"[AUDIT] {exc}\n")
        return 2

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        caps = report["capabilities"]
        print(f"[AUDIT] Report written: {os.path.abspath(args.output)}")
        print(f"[AUDIT] Raw logs dir:   {report['raw_logs_dir']}")
        for name in ("wifi", "ble", "lte_diag", "gnss", "slpi_qmi_imu"):
            print(f"  - {name:13s}: {caps[name]['verdict']:11s} ({caps[name]['reason']})")
        dh = report["daemon_health"]
        print(
            f"[AUDIT] Daemon health: ok={dh['ok']} "
            f"all_pids_unchanged={dh['all_pids_unchanged']} "
            f"diag_bytes_dropped={dh['diag_bytes_dropped']}"
        )

    return 0 if report["daemon_health"]["ok"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
