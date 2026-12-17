#!/usr/bin/env python3
"""Standalone hardware feasibility probe for Wi-Fi Direct / ad-hoc P2P coexistence.

Tests whether Wi-Fi Direct (P2P-client / P2P-GO) or ad-hoc (IBSS) interfaces on
the Lenovo Tab 4 10 Plus (TB-X704V, Snapdragon 636, LineageOS 18.1) can coexist
with wpa_supplicant SCAN_RESULTS polling (deck/rf_collector.py:L7,L124) without
breaking RF recon scanning.

Design rules:
- Non-destructive by default: inspects kernel/driver capabilities via `iw phy`,
  `iw dev`, and passive wpa_supplicant `SCAN_RESULTS` polling.
- Explicit `--active-p2p-test` flag is required before issuing `P2P_FIND` or
  creating a temporary P2P/IBSS check; always cleans up in a finally block.
- ZERO-MOCK: When run off-device (missing wpa_supplicant control socket or `iw`),
  reports `STANDBY` / `UNVERIFIED_OFF_DEVICE` and never fabricates hardware support.
"""

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time

DEFAULT_WPA_SOCK = "/data/misc/wifi/sockets/wlan0"
DEFAULT_P2P_SOCK = "/data/misc/wifi/sockets/p2p0"


def _run_cmd(cmd, timeout=5.0):
    exe = shutil.which(cmd[0])
    if not exe:
        return {"available": False, "returncode": None, "stdout": "", "stderr": f"{cmd[0]} not found"}
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return {
            "available": True,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"available": True, "returncode": -1, "stdout": "", "stderr": str(exc)}


def wpa_ctrl_cmd(sock_path, cmd, timeout=4.0):
    """Send a single command to a wpa_supplicant UNIX datagram control socket."""
    if not sock_path or not os.path.exists(sock_path):
        return {"ok": False, "status": "STANDBY_SOCKET_MISSING", "reply": "", "error": f"socket not found: {sock_path}"}

    sock_dir = os.path.dirname(sock_path) or "/tmp"
    client_path = os.path.join(sock_dir, f"p2p_probe_{os.getpid()}_{int(time.time() * 1000) % 100000}")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        try:
            os.unlink(client_path)
        except OSError:
            pass
        s.bind(client_path)
        try:
            os.chmod(client_path, 0o666)
        except OSError:
            pass
        s.connect(sock_path)
        s.sendall(cmd.encode("utf-8"))
        s.settimeout(timeout)
        chunks = []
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
        reply = "\n".join(chunks).strip()
        if not reply or reply.startswith("FAIL"):
            return {"ok": False, "status": "WPA_CMD_FAILED", "reply": reply, "error": reply or "empty reply"}
        return {"ok": True, "status": "OK", "reply": reply, "error": None}
    except OSError as exc:
        return {"ok": False, "status": "WPA_SOCKET_ERROR", "reply": "", "error": str(exc)}
    finally:
        s.close()
        try:
            os.unlink(client_path)
        except OSError:
            pass


def parse_iw_phy_capabilities(iw_phy_output):
    """Parse `iw phy` output for supported interface modes and valid interface combinations."""
    modes = []
    combinations = []
    in_modes = False
    in_combos = False

    for raw in (iw_phy_output or "").splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if stripped.startswith("Supported interface modes:"):
            in_modes = True
            in_combos = False
            continue
        if stripped.startswith("valid interface combinations:"):
            in_modes = False
            in_combos = True
            continue
        if in_modes:
            if stripped.startswith("* "):
                modes.append(stripped[2:].strip())
            elif stripped and not line.startswith("\t\t"):
                in_modes = False
        elif in_combos:
            if stripped.startswith("* "):
                combinations.append(stripped[2:].strip())
            elif stripped and not line.startswith("\t\t"):
                in_combos = False

    has_p2p_combo = any(
        ("managed" in c and ("P2P-client" in c or "P2P-GO" in c))
        for c in combinations
    )
    has_ibss_combo = any(
        ("managed" in c and "IBSS" in c)
        for c in combinations
    )

    return {
        "supported_modes": modes,
        "valid_combinations": combinations,
        "supports_p2p_with_managed": has_p2p_combo,
        "supports_ibss_with_managed": has_ibss_combo,
    }


def count_scan_results_bssids(reply_text):
    """Count real BSSID rows returned by wpa_supplicant SCAN_RESULTS."""
    if not reply_text:
        return 0
    lines = reply_text.splitlines()
    count = 0
    for ln in lines[1:]:
        parts = ln.split("\t")
        if len(parts) >= 5 and ":" in parts[0]:
            count += 1
    return count


def run_probe(wpa_sock=DEFAULT_WPA_SOCK, p2p_sock=DEFAULT_P2P_SOCK, active_p2p_test=False, poll_count=3, poll_interval=1.0):
    """Execute hardware feasibility probe and return structured JSON-serializable report."""
    report = {
        "ts": round(time.time(), 3),
        "wpa_sock": wpa_sock,
        "p2p_sock": p2p_sock,
        "active_p2p_test": bool(active_p2p_test),
        "state": "STANDBY",
        "feasible": "UNVERIFIED_OFF_DEVICE",
        "iw_dev": None,
        "iw_phy": None,
        "wpa_scan_baseline": None,
        "active_p2p_result": None,
        "findings": [],
        "recommendation": (
            "Use standard LAN/hotspot UDP broadcast + authenticated HTTP delta-sync "
            "(deck/lab/swarm_node.py) until on-device TB-X704V probe passes."
        ),
    }

    iw_dev_res = _run_cmd(["iw", "dev"])
    iw_phy_res = _run_cmd(["iw", "phy"])

    if iw_dev_res["available"] and iw_dev_res["returncode"] == 0:
        ifaces = re.findall(r"Interface\s+(\S+)", iw_dev_res["stdout"])
        report["iw_dev"] = {"ok": True, "interfaces": ifaces}
    else:
        report["iw_dev"] = {"ok": False, "error": iw_dev_res["stderr"] or "iw dev failed"}
        report["findings"].append("iw dev unavailable or returned non-zero; wireless interface list unverified.")

    if iw_phy_res["available"] and iw_phy_res["returncode"] == 0:
        caps = parse_iw_phy_capabilities(iw_phy_res["stdout"])
        report["iw_phy"] = {"ok": True, **caps}
        if caps["supports_p2p_with_managed"]:
            report["findings"].append("Driver advertises concurrent managed + P2P interface combination.")
        else:
            report["findings"].append("Driver does NOT advertise concurrent managed + P2P combination.")
        if caps["supports_ibss_with_managed"]:
            report["findings"].append("Driver advertises concurrent managed + IBSS (ad-hoc) combination.")
        else:
            report["findings"].append("Driver does NOT advertise concurrent managed + IBSS (ad-hoc) combination.")
    else:
        report["iw_phy"] = {"ok": False, "error": iw_phy_res["stderr"] or "iw phy failed"}
        report["findings"].append("iw phy unavailable; driver interface combinations unverified.")

    # Baseline wpa_supplicant SCAN_RESULTS polling (non-destructive)
    baseline_samples = []
    baseline_ok = True
    for i in range(max(1, int(poll_count))):
        res = wpa_ctrl_cmd(wpa_sock, "SCAN_RESULTS")
        bssid_count = count_scan_results_bssids(res["reply"]) if res["ok"] else 0
        baseline_samples.append({
            "attempt": i + 1,
            "ok": res["ok"],
            "status": res["status"],
            "bssid_count": bssid_count,
            "error": res["error"],
        })
        if not res["ok"]:
            baseline_ok = False
            break
        if i + 1 < poll_count:
            time.sleep(poll_interval)

    report["wpa_scan_baseline"] = {
        "ok": baseline_ok,
        "samples": baseline_samples,
    }

    if not baseline_ok:
        report["state"] = "STANDBY"
        report["feasible"] = "UNVERIFIED_OFF_DEVICE"
        report["findings"].append(
            f"wpa_supplicant control socket {wpa_sock} unavailable; probe cannot verify live scan coexistence."
        )
        return report

    report["state"] = "PROBED"

    if not active_p2p_test:
        report["feasible"] = "UNVERIFIED_PASSIVE_ONLY"
        report["findings"].append(
            "Baseline wpa_supplicant SCAN_RESULTS succeeded; rerun with --active-p2p-test on TB-X704V "
            "to verify concurrent P2P_FIND does not interrupt SCAN_RESULTS."
        )
        return report

    # Explicit opt-in active P2P coexistence test on device
    target_p2p_sock = p2p_sock if os.path.exists(p2p_sock) else wpa_sock
    p2p_start = wpa_ctrl_cmd(target_p2p_sock, "P2P_FIND 10")
    concurrent_samples = []
    concurrent_ok = False
    try:
        if p2p_start["ok"]:
            concurrent_ok = True
            for i in range(max(1, int(poll_count))):
                time.sleep(poll_interval)
                res = wpa_ctrl_cmd(wpa_sock, "SCAN_RESULTS")
                bssid_count = count_scan_results_bssids(res["reply"]) if res["ok"] else 0
                concurrent_samples.append({
                    "attempt": i + 1,
                    "ok": res["ok"],
                    "status": res["status"],
                    "bssid_count": bssid_count,
                    "error": res["error"],
                })
                if not res["ok"]:
                    concurrent_ok = False
    finally:
        if p2p_start["ok"]:
            wpa_ctrl_cmd(target_p2p_sock, "P2P_STOP_FIND")

    report["active_p2p_result"] = {
        "p2p_sock_used": target_p2p_sock,
        "p2p_find_started": p2p_start["ok"],
        "p2p_find_reply": p2p_start["reply"] or p2p_start["error"],
        "concurrent_scan_ok": concurrent_ok,
        "samples": concurrent_samples,
    }

    if p2p_start["ok"] and concurrent_ok:
        report["feasible"] = True
        report["findings"].append(
            "PASS: wpa_supplicant SCAN_RESULTS continued responding during active P2P_FIND."
        )
        report["recommendation"] = (
            "P2P_FIND coexists with wpa_supplicant SCAN_RESULTS on this hardware; "
            "proceed to 24-hour soak test before enabling P2P transport."
        )
    else:
        report["feasible"] = False
        report["findings"].append(
            "FAIL: P2P_FIND failed or disrupted wpa_supplicant SCAN_RESULTS polling."
        )
        report["recommendation"] = (
            "Do NOT enable Wi-Fi Direct/ad-hoc P2P; keep LAN/hotspot UDP broadcast transport."
        )

    return report


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="TB-X704V Wi-Fi Direct / ad-hoc P2P coexistence feasibility probe"
    )
    p.add_argument("--wpa-sock", default=DEFAULT_WPA_SOCK, help="wpa_supplicant control socket path")
    p.add_argument("--p2p-sock", default=DEFAULT_P2P_SOCK, help="Optional dedicated p2p0 control socket path")
    p.add_argument(
        "--active-p2p-test",
        action="store_true",
        help="Opt-in: issue P2P_FIND 10 while polling SCAN_RESULTS (on-device TB-X704V only)",
    )
    p.add_argument("--poll-count", type=int, default=3, help="Number of SCAN_RESULTS polls per phase")
    p.add_argument("--poll-interval", type=float, default=1.0, help="Seconds between SCAN_RESULTS polls")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    report = run_probe(
        wpa_sock=args.wpa_sock,
        p2p_sock=args.p2p_sock,
        active_p2p_test=args.active_p2p_test,
        poll_count=args.poll_count,
        poll_interval=args.poll_interval,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
