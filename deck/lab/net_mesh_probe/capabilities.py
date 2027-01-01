"""Stage 1 strictly read-only chroot kernel networking capability probe.

Checks without mutating any network interface, route, rule, or qdisc:
1. ``/dev/net/tun`` node existence, symlink safety, character device status,
   major/minor numbers (expected 10:200 on Linux), and permissions.
2. WireGuard generic netlink family visibility via pure-Python stdlib
   ``AF_NETLINK`` (``NETLINK_GENERIC`` / ``GENL_ID_CTRL`` /
   ``CTRL_CMD_GETFAMILY`` for ``"wireguard"``).
3. Binary availability for ``ip``, ``tc``, ``wg``, and ``bridge``.
4. Android ``netd`` policy routing state via read-only ``ip rule show`` and
   ``ip route show table all`` (falling back to ``ip route show``).
5. Existing queueing disciplines via read-only ``tc qdisc show``.
6. Read-only Linux bridge and HTB readiness checks.

ZERO-MOCK: Never fabricates kernel hooks, device numbers, or binary paths.
"""

from __future__ import annotations

import errno
import os
import shutil
import socket
import stat
import struct
import subprocess
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import (
    DEFAULT_TUN_PATH,
    REQUIRED_BINARIES,
    STANDBY_BINARY_MISSING,
    STANDBY_PERMISSION_DENIED,
    STANDBY_TUN_ABSENT,
    STANDBY_TUN_INVALID_NODE,
    STANDBY_TUN_PERMISSION_DENIED,
    STANDBY_WG_NETLINK_ABSENT,
    STANDBY_WG_NETLINK_UNAVAILABLE,
)

# Linux Netlink / Generic Netlink constants (uapi/linux/netlink.h, genetlink.h).
NETLINK_GENERIC = 16
NLMSG_NOOP = 1
NLMSG_ERROR = 2
NLMSG_DONE = 3
NLM_F_REQUEST = 0x01
NLM_F_ACK = 0x04

GENL_ID_CTRL = 0x10
CTRL_CMD_GETFAMILY = 3
CTRL_ATTR_FAMILY_ID = 1
CTRL_ATTR_FAMILY_NAME = 2

EXPECTED_TUN_MAJOR = 10
EXPECTED_TUN_MINOR = 200

DEFAULT_CMD_TIMEOUT = 5.0
MAX_RAW_OUTPUT_CHARS = 8192

CommandRunner = Callable[[Sequence[str], float], Tuple[int, str, str]]


def default_run_command(
    cmd: Sequence[str],
    timeout: float = DEFAULT_CMD_TIMEOUT,
) -> Tuple[int, str, str]:
    """Execute a read-only command safely with bounded timeout."""
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except subprocess.TimeoutExpired:
        return 124, "", f"command timed out after {timeout}s"
    except OSError as exc:
        return 126, "", str(exc)


def _align4(length: int) -> int:
    return (length + 3) & ~3


def build_genl_getfamily_request(
    family_name: str = "wireguard",
    seq: int = 1,
    pid: int = 0,
) -> bytes:
    """Build a raw Linux Generic Netlink CTRL_CMD_GETFAMILY request packet."""
    name_bytes = family_name.encode("ascii") + b"\x00"
    nla_len = 4 + len(name_bytes)
    nla_pad = _align4(nla_len) - nla_len
    nlattr = struct.pack("=HH", nla_len, CTRL_ATTR_FAMILY_NAME) + name_bytes + (b"\x00" * nla_pad)

    genlhdr = struct.pack("=BBH", CTRL_CMD_GETFAMILY, 1, 0)
    total_len = 16 + len(genlhdr) + len(nlattr)
    nlhdr = struct.pack(
        "=IHHII",
        total_len,
        GENL_ID_CTRL,
        NLM_F_REQUEST | NLM_F_ACK,
        seq,
        pid,
    )
    return nlhdr + genlhdr + nlattr


def parse_genl_getfamily_response(
    data: bytes,
    expected_name: str = "wireguard",
) -> Dict[str, Any]:
    """Parse raw Linux Generic Netlink response bytes for CTRL_CMD_GETFAMILY."""
    if len(data) < 16:
        return {
            "available": False,
            "status": "STANDBY",
            "reason": STANDBY_WG_NETLINK_UNAVAILABLE,
            "family_id": None,
            "family_name": None,
            "detail": f"truncated netlink response ({len(data)} bytes)",
        }

    offset = 0
    while offset + 16 <= len(data):
        nlmsg_len, nlmsg_type, _nlmsg_flags, _nlmsg_seq, _nlmsg_pid = struct.unpack_from(
            "=IHHII", data, offset
        )
        if nlmsg_len < 16 or offset + nlmsg_len > len(data):
            break

        payload = data[offset + 16 : offset + nlmsg_len]

        if nlmsg_type == NLMSG_ERROR:
            if len(payload) < 4:
                return {
                    "available": False,
                    "status": "STANDBY",
                    "reason": STANDBY_WG_NETLINK_UNAVAILABLE,
                    "family_id": None,
                    "family_name": None,
                    "detail": "malformed NLMSG_ERROR payload",
                }
            err_code = struct.unpack_from("=i", payload, 0)[0]
            if err_code == 0:
                offset += _align4(nlmsg_len)
                continue
            posix_err = abs(err_code)
            if posix_err == errno.ENOENT:
                return {
                    "available": False,
                    "status": "STANDBY",
                    "reason": STANDBY_WG_NETLINK_ABSENT,
                    "family_id": None,
                    "family_name": None,
                    "detail": f"generic netlink family '{expected_name}' not registered (ENOENT)",
                }
            if posix_err in (errno.EPERM, errno.EACCES):
                return {
                    "available": False,
                    "status": "STANDBY",
                    "reason": STANDBY_PERMISSION_DENIED,
                    "family_id": None,
                    "family_name": None,
                    "detail": f"netlink permission denied (errno={posix_err})",
                }
            return {
                "available": False,
                "status": "STANDBY",
                "reason": STANDBY_WG_NETLINK_UNAVAILABLE,
                "family_id": None,
                "family_name": None,
                "detail": f"netlink error errno={posix_err}",
            }

        if nlmsg_type == GENL_ID_CTRL and len(payload) >= 4:
            family_id: Optional[int] = None
            family_name: Optional[str] = None
            attr_off = 4  # skip genlmsghdr
            while attr_off + 4 <= len(payload):
                nla_len, nla_type = struct.unpack_from("=HH", payload, attr_off)
                if nla_len < 4 or attr_off + nla_len > len(payload):
                    break
                attr_val = payload[attr_off + 4 : attr_off + nla_len]
                # Mask off NLA_F_NESTED / NLA_F_NET_BYTEORDER flags (bits 14..15).
                raw_type = nla_type & 0x3FFF
                if raw_type == CTRL_ATTR_FAMILY_ID and len(attr_val) >= 2:
                    family_id = struct.unpack_from("=H", attr_val, 0)[0]
                elif raw_type == CTRL_ATTR_FAMILY_NAME:
                    family_name = attr_val.split(b"\x00", 1)[0].decode("ascii", "replace")
                attr_off += _align4(nla_len)

            if family_name == expected_name and family_id is not None:
                return {
                    "available": True,
                    "status": "OK",
                    "reason": "OK",
                    "family_id": family_id,
                    "family_name": family_name,
                    "detail": f"wireguard generic netlink family id={family_id}",
                }

        offset += _align4(nlmsg_len)

    return {
        "available": False,
        "status": "STANDBY",
        "reason": STANDBY_WG_NETLINK_ABSENT,
        "family_id": None,
        "family_name": None,
        "detail": f"generic netlink family '{expected_name}' not found in response",
    }


def probe_wireguard_netlink(timeout: float = 2.0) -> Dict[str, Any]:
    """Query Linux Generic Netlink for the 'wireguard' family (strictly read-only)."""
    if not hasattr(socket, "AF_NETLINK"):
        return {
            "available": False,
            "status": "STANDBY",
            "reason": STANDBY_WG_NETLINK_UNAVAILABLE,
            "family_id": None,
            "family_name": None,
            "detail": "AF_NETLINK not supported by this Python/OS",
        }

    sock: Optional[socket.socket] = None
    try:
        sock = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_GENERIC)
        sock.settimeout(timeout)
        sock.bind((0, 0))
        req = build_genl_getfamily_request("wireguard", seq=1, pid=0)
        sock.send(req)
        raw = sock.recv(4096)
        return parse_genl_getfamily_response(raw, expected_name="wireguard")
    except PermissionError as exc:
        return {
            "available": False,
            "status": "STANDBY",
            "reason": STANDBY_PERMISSION_DENIED,
            "family_id": None,
            "family_name": None,
            "detail": f"netlink socket permission denied: {exc}",
        }
    except OSError as exc:
        reason = (
            STANDBY_PERMISSION_DENIED
            if exc.errno in (errno.EPERM, errno.EACCES)
            else STANDBY_WG_NETLINK_UNAVAILABLE
        )
        return {
            "available": False,
            "status": "STANDBY",
            "reason": reason,
            "family_id": None,
            "family_name": None,
            "detail": f"netlink query failed: {exc}",
        }
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def probe_tun_device(tun_path: str = DEFAULT_TUN_PATH) -> Dict[str, Any]:
    """Inspect ``/dev/net/tun`` node presence, device numbers, and permissions."""
    if os.path.islink(tun_path):
        return {
            "path": tun_path,
            "exists": True,
            "is_symlink": True,
            "is_char_device": False,
            "major": None,
            "minor": None,
            "mode_octal": None,
            "readable": False,
            "writable": False,
            "available": False,
            "status": "STANDBY",
            "reason": STANDBY_TUN_INVALID_NODE,
            "detail": f"{tun_path} is a symlink (refused)",
        }

    try:
        st = os.lstat(tun_path)
    except FileNotFoundError:
        return {
            "path": tun_path,
            "exists": False,
            "is_symlink": False,
            "is_char_device": False,
            "major": None,
            "minor": None,
            "mode_octal": None,
            "readable": False,
            "writable": False,
            "available": False,
            "status": "STANDBY",
            "reason": STANDBY_TUN_ABSENT,
            "detail": f"{tun_path} does not exist",
        }
    except PermissionError as exc:
        return {
            "path": tun_path,
            "exists": False,
            "is_symlink": False,
            "is_char_device": False,
            "major": None,
            "minor": None,
            "mode_octal": None,
            "readable": False,
            "writable": False,
            "available": False,
            "status": "STANDBY",
            "reason": STANDBY_TUN_PERMISSION_DENIED,
            "detail": f"cannot stat {tun_path}: {exc}",
        }
    except OSError as exc:
        return {
            "path": tun_path,
            "exists": False,
            "is_symlink": False,
            "is_char_device": False,
            "major": None,
            "minor": None,
            "mode_octal": None,
            "readable": False,
            "writable": False,
            "available": False,
            "status": "STANDBY",
            "reason": STANDBY_TUN_ABSENT,
            "detail": f"stat failed for {tun_path}: {exc}",
        }

    is_char = stat.S_ISCHR(st.st_mode)
    major = os.major(st.st_rdev) if is_char else None
    minor = os.minor(st.st_rdev) if is_char else None
    mode_octal = oct(stat.S_IMODE(st.st_mode))
    readable = os.access(tun_path, os.R_OK)
    writable = os.access(tun_path, os.W_OK)

    if not is_char or (major, minor) != (EXPECTED_TUN_MAJOR, EXPECTED_TUN_MINOR):
        return {
            "path": tun_path,
            "exists": True,
            "is_symlink": False,
            "is_char_device": is_char,
            "major": major,
            "minor": minor,
            "mode_octal": mode_octal,
            "readable": readable,
            "writable": writable,
            "available": False,
            "status": "STANDBY",
            "reason": STANDBY_TUN_INVALID_NODE,
            "detail": (
                f"{tun_path} is not char device {EXPECTED_TUN_MAJOR}:{EXPECTED_TUN_MINOR} "
                f"(is_char={is_char}, major={major}, minor={minor})"
            ),
        }

    if not (readable and writable):
        return {
            "path": tun_path,
            "exists": True,
            "is_symlink": False,
            "is_char_device": True,
            "major": major,
            "minor": minor,
            "mode_octal": mode_octal,
            "readable": readable,
            "writable": writable,
            "available": False,
            "status": "STANDBY",
            "reason": STANDBY_TUN_PERMISSION_DENIED,
            "detail": f"{tun_path} lacks read/write permission (mode={mode_octal})",
        }

    return {
        "path": tun_path,
        "exists": True,
        "is_symlink": False,
        "is_char_device": True,
        "major": major,
        "minor": minor,
        "mode_octal": mode_octal,
        "readable": True,
        "writable": True,
        "available": True,
        "status": "OK",
        "reason": "OK",
        "detail": f"{tun_path} char {major}:{minor} mode={mode_octal}",
    }


def probe_binaries(
    binaries: Sequence[str] = REQUIRED_BINARIES,
    *,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    run_cmd: CommandRunner = default_run_command,
) -> Dict[str, Any]:
    """Check availability and read-only version strings of required binaries."""
    version_flags: Dict[str, List[str]] = {
        "ip": ["-V"],
        "tc": ["-V"],
        "wg": ["--version"],
        "bridge": ["-V"],
    }
    found: Dict[str, Dict[str, Any]] = {}
    missing: List[str] = []

    for name in binaries:
        resolved = which_fn(name)
        if not resolved:
            missing.append(name)
            found[name] = {
                "available": False,
                "path": None,
                "version": None,
                "status": "STANDBY",
                "reason": STANDBY_BINARY_MISSING,
            }
            continue

        version_str: Optional[str] = None
        vflags = version_flags.get(name)
        if vflags:
            rc, out, err = run_cmd([resolved] + vflags, DEFAULT_CMD_TIMEOUT)
            raw_ver = (out or err).strip()
            if rc == 0 and raw_ver:
                version_str = raw_ver.splitlines()[0][:200]

        found[name] = {
            "available": True,
            "path": resolved,
            "version": version_str,
            "status": "OK",
            "reason": "OK",
        }

    return {
        "status": "OK" if not missing else "STANDBY",
        "reason": "OK" if not missing else STANDBY_BINARY_MISSING,
        "missing": missing,
        "tools": found,
    }


def parse_ip_rules(stdout: str) -> List[Dict[str, Any]]:
    """Parse ``ip rule show`` output into structured entries."""
    rules: List[Dict[str, Any]] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        priority: Optional[int] = None
        body = line
        if ":" in line:
            prefix, rest = line.split(":", 1)
            try:
                priority = int(prefix.strip())
                body = rest.strip()
            except ValueError:
                pass
        table: Optional[str] = None
        to_dest: Optional[str] = None
        tokens = body.split()
        for idx, tok in enumerate(tokens):
            if tok == "lookup" and idx + 1 < len(tokens):
                table = tokens[idx + 1]
            elif tok == "to" and idx + 1 < len(tokens):
                to_dest = tokens[idx + 1]
        rules.append(
            {
                "priority": priority,
                "to": to_dest,
                "table": table,
                "raw": line,
            }
        )
    return rules


def parse_ip_routes(stdout: str) -> List[Dict[str, Any]]:
    """Parse ``ip route show [table all]`` output into structured entries."""
    routes: List[Dict[str, Any]] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        tokens = line.split()
        dest = tokens[0] if tokens else None
        dev: Optional[str] = None
        table: Optional[str] = None
        via: Optional[str] = None
        for idx, tok in enumerate(tokens):
            if tok == "dev" and idx + 1 < len(tokens):
                dev = tokens[idx + 1]
            elif tok == "table" and idx + 1 < len(tokens):
                table = tokens[idx + 1]
            elif tok == "via" and idx + 1 < len(tokens):
                via = tokens[idx + 1]
        routes.append(
            {
                "destination": dest,
                "dev": dev,
                "via": via,
                "table": table or "main",
                "raw": line,
            }
        )
    return routes


def parse_tc_qdiscs(stdout: str) -> List[Dict[str, Any]]:
    """Parse ``tc qdisc show`` output into structured entries."""
    qdiscs: List[Dict[str, Any]] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        tokens = line.split()
        # Expected format: qdisc <kind> <handle> dev <iface> [root|parent <id>] ...
        kind = tokens[1] if len(tokens) > 1 and tokens[0] == "qdisc" else None
        handle = tokens[2] if len(tokens) > 2 and tokens[0] == "qdisc" else None
        dev: Optional[str] = None
        parent: Optional[str] = None
        is_root = "root" in tokens
        for idx, tok in enumerate(tokens):
            if tok == "dev" and idx + 1 < len(tokens):
                dev = tokens[idx + 1]
            elif tok == "parent" and idx + 1 < len(tokens):
                parent = tokens[idx + 1]
        qdiscs.append(
            {
                "kind": kind,
                "handle": handle,
                "dev": dev,
                "root": is_root,
                "parent": "root" if is_root else parent,
                "raw": line,
            }
        )
    return qdiscs


def probe_netd_routing(
    *,
    ip_path: Optional[str],
    run_cmd: CommandRunner = default_run_command,
) -> Dict[str, Any]:
    """Capture current Android netd ``ip rule`` and ``ip route`` tables (read-only)."""
    if not ip_path:
        return {
            "status": "STANDBY",
            "reason": STANDBY_BINARY_MISSING,
            "rules": [],
            "routes": [],
            "tables_seen": [],
            "raw_rules": None,
            "raw_routes": None,
        }

    rule_rc, rule_out, rule_err = run_cmd([ip_path, "rule", "show"], DEFAULT_CMD_TIMEOUT)
    route_rc, route_out, route_err = run_cmd(
        [ip_path, "route", "show", "table", "all"], DEFAULT_CMD_TIMEOUT
    )
    if route_rc != 0:
        route_rc, route_out, route_err = run_cmd([ip_path, "route", "show"], DEFAULT_CMD_TIMEOUT)

    rules = parse_ip_rules(rule_out) if rule_rc == 0 else []
    routes = parse_ip_routes(route_out) if route_rc == 0 else []
    tables = sorted(
        {
            t
            for t in (
                [r["table"] for r in rules if r.get("table")]
                + [r["table"] for r in routes if r.get("table")]
            )
            if t
        }
    )

    ok = rule_rc == 0 and route_rc == 0
    return {
        "status": "OK" if ok else "STANDBY",
        "reason": "OK" if ok else "STANDBY_IP_QUERY_FAILED",
        "rule_count": len(rules),
        "route_count": len(routes),
        "tables_seen": tables,
        "rules": rules,
        "routes": routes,
        "raw_rules": rule_out[:MAX_RAW_OUTPUT_CHARS] if rule_rc == 0 else None,
        "raw_routes": route_out[:MAX_RAW_OUTPUT_CHARS] if route_rc == 0 else None,
        "errors": {
            "ip_rule": rule_err.strip() if rule_rc != 0 else None,
            "ip_route": route_err.strip() if route_rc != 0 else None,
        },
    }


def probe_qdiscs(
    *,
    tc_path: Optional[str],
    run_cmd: CommandRunner = default_run_command,
) -> Dict[str, Any]:
    """Capture current ``tc qdisc show`` output (strictly read-only)."""
    if not tc_path:
        return {
            "status": "STANDBY",
            "reason": STANDBY_BINARY_MISSING,
            "qdisc_count": 0,
            "qdiscs": [],
            "htb_active_interfaces": [],
            "raw": None,
            "error": "tc binary missing",
        }

    rc, out, err = run_cmd([tc_path, "qdisc", "show"], DEFAULT_CMD_TIMEOUT)
    if rc != 0:
        return {
            "status": "STANDBY",
            "reason": "STANDBY_TC_QUERY_FAILED",
            "qdisc_count": 0,
            "qdiscs": [],
            "htb_active_interfaces": [],
            "raw": None,
            "error": err.strip() or f"tc exited with code {rc}",
        }

    qdiscs = parse_tc_qdiscs(out)
    htb_ifaces = sorted({q["dev"] for q in qdiscs if q.get("kind") == "htb" and q.get("dev")})
    return {
        "status": "OK",
        "reason": "OK",
        "qdisc_count": len(qdiscs),
        "qdiscs": qdiscs,
        "htb_active_interfaces": htb_ifaces,
        "raw": out[:MAX_RAW_OUTPUT_CHARS],
        "error": None,
    }


def probe_bridge_capability(
    *,
    ip_path: Optional[str],
    bridge_path: Optional[str],
    run_cmd: CommandRunner = default_run_command,
    sys_bridge_path: str = "/sys/module/bridge",
) -> Dict[str, Any]:
    """Check read-only Linux bridge visibility without creating any bridge."""
    sys_module_present = os.path.isdir(sys_bridge_path)
    existing_bridges: List[str] = []
    ip_query_ok = False
    if ip_path:
        rc, out, _ = run_cmd([ip_path, "link", "show", "type", "bridge"], DEFAULT_CMD_TIMEOUT)
        if rc == 0:
            ip_query_ok = True
            for line in out.splitlines():
                if line and not line.startswith(" "):
                    parts = line.split(":")
                    if len(parts) >= 2:
                        existing_bridges.append(parts[1].strip())

    available = bool(bridge_path) or sys_module_present or ip_query_ok
    return {
        "status": "OK" if bridge_path and available else "STANDBY",
        "reason": "OK" if bridge_path and available else STANDBY_BINARY_MISSING,
        "bridge_binary": bridge_path,
        "sys_module_bridge": sys_module_present,
        "ip_bridge_query_ok": ip_query_ok,
        "existing_bridges": existing_bridges,
    }


def run_stage1_capabilities(
    *,
    tun_path: str = DEFAULT_TUN_PATH,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    run_cmd: CommandRunner = default_run_command,
    netlink_probe_fn: Callable[[], Dict[str, Any]] = probe_wireguard_netlink,
    sys_bridge_path: str = "/sys/module/bridge",
) -> Dict[str, Any]:
    """Execute the full Stage 1 strictly read-only chroot capability probe."""
    tun = probe_tun_device(tun_path=tun_path)
    wg_netlink = netlink_probe_fn()
    bins = probe_binaries(REQUIRED_BINARIES, which_fn=which_fn, run_cmd=run_cmd)

    ip_path = bins["tools"]["ip"]["path"]
    tc_path = bins["tools"]["tc"]["path"]
    bridge_path = bins["tools"]["bridge"]["path"]

    routing = probe_netd_routing(ip_path=ip_path, run_cmd=run_cmd)
    qdiscs = probe_qdiscs(tc_path=tc_path, run_cmd=run_cmd)
    bridge = probe_bridge_capability(
        ip_path=ip_path,
        bridge_path=bridge_path,
        run_cmd=run_cmd,
        sys_bridge_path=sys_bridge_path,
    )

    standby_reasons: List[str] = []
    if not tun["available"]:
        standby_reasons.append(tun["reason"])
    if not wg_netlink["available"]:
        standby_reasons.append(wg_netlink["reason"])
    if bins["missing"]:
        standby_reasons.append(f"{STANDBY_BINARY_MISSING}:{','.join(bins['missing'])}")
    if routing["status"] != "OK":
        standby_reasons.append(routing["reason"])
    if qdiscs["status"] != "OK":
        standby_reasons.append(qdiscs["reason"])

    # Deduplicate while preserving order.
    dedup_reasons = list(dict.fromkeys(standby_reasons))
    overall_status = "OK" if not dedup_reasons else "STANDBY"

    return {
        "stage": "stage1_readonly_capabilities",
        "read_only": True,
        "status": overall_status,
        "standby_reasons": dedup_reasons,
        "tun": tun,
        "wireguard_netlink": wg_netlink,
        "binaries": bins,
        "bridge": bridge,
        "netd_routing": routing,
        "tc_qdiscs": qdiscs,
    }
