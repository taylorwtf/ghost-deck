"""Stage 2A ephemeral WireGuard tunnel verification (offline-first, zero-mock).

Creates an ephemeral ``wg-lab0`` interface on a dedicated non-conflicting
subnet (default ``10.99.77.1/30``), generates ephemeral Curve25519 keys in
``0600`` runtime files under ``/data/local/lab/net_mesh_probe/keys/``,
completes a real handshake against either a local loopback peer (``wg-lab1``
on ``10.99.77.2/30``) or an explicit LAN/Scout peer endpoint, and verifies real
encrypted packet counters from ``wg show <iface> dump``.

Constraints:
- Never uses ``veth``, ``vxlan``, ``nftables``, or loadable kernel modules.
- Never fabricates handshake timestamps or RX/TX byte counters.
"""

from __future__ import annotations

import ipaddress
import os
import shutil
import socket
import stat
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import (
    DEFAULT_WG_IFACE,
    DEFAULT_WG_LOCAL_CIDR,
    DEFAULT_WG_LOCAL_PORT,
    DEFAULT_WG_PEER_CIDR,
    DEFAULT_WG_PEER_IFACE,
    DEFAULT_WG_PEER_PORT,
    DEFAULT_WG_ROUTE_TABLE,
    DEFAULT_WG_RULE_PRIORITY,
    STANDBY_BINARY_MISSING,
    STANDBY_HANDSHAKE_TIMEOUT,
    STANDBY_INVALID_PEER_CONFIG,
    STANDBY_NETNS_UNAVAILABLE,
    STANDBY_PERMISSION_DENIED,
    STANDBY_WG_SETUP_FAILED,
)
from .capabilities import CommandRunner, default_run_command, parse_ip_rules


def _write_secret_file(path: str, secret: str) -> None:
    """Write a private key with strict 0600 permissions (refusing symlinks)."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    if os.path.islink(path):
        os.unlink(path)
    flags = os.O_CREAT | os.O_WRONLY | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, (secret.strip() + "\n").encode("ascii"))
    finally:
        os.close(fd)


def _norm_optional_str(value: Optional[str]) -> Optional[str]:
    """Strip whitespace from an optional string, treating blank values as None."""
    if value is None:
        return None
    stripped = str(value).strip()
    return stripped or None


def validate_remote_peer_config(
    peer_endpoint: Optional[str],
    peer_public_key: Optional[str],
    local_private_key_file: Optional[str],
) -> Tuple[bool, str, str]:
    """Validate remote peer flags: require all three together, or none (local_loopback)."""
    ep = _norm_optional_str(peer_endpoint)
    pub = _norm_optional_str(peer_public_key)
    key_file = _norm_optional_str(local_private_key_file)
    fields = (
        ("--peer-endpoint", ep),
        ("--peer-public-key", pub),
        ("--wg-private-key-file", key_file),
    )
    provided = [flag for flag, val in fields if val is not None]
    missing = [flag for flag, val in fields if val is None]
    if not provided:
        return True, "OK", "local_loopback"
    if not missing:
        return True, "OK", "remote_peer"
    return (
        False,
        STANDBY_INVALID_PEER_CONFIG,
        (
            "remote_peer mode requires --peer-endpoint, --peer-public-key, and "
            f"--wg-private-key-file together (missing: {', '.join(missing)})"
        ),
    )


def _derive_wg_pubkey(
    wg_path: str,
    private_key: str,
    *,
    pubkey_runner: Optional[Callable[[str, str], Tuple[int, str, str]]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Derive a Curve25519 public key from a private key via ``wg pubkey``."""
    priv = private_key.strip()
    if not priv:
        return None, "empty private key"

    if pubkey_runner is not None:
        prc, pub_out, pub_err = pubkey_runner(wg_path, priv)
    else:
        try:
            proc = subprocess.run(
                [wg_path, "pubkey"],
                input=priv + "\n",
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            prc, pub_out, pub_err = proc.returncode, proc.stdout or "", proc.stderr or ""
        except (OSError, subprocess.TimeoutExpired) as exc:
            return None, str(exc)

    if prc != 0 or not pub_out.strip():
        return None, pub_err.strip() or f"wg pubkey failed (rc={prc})"
    return pub_out.strip(), None


def _load_local_private_key_file(
    key_path: str,
    wg_path: str,
    *,
    pubkey_runner: Optional[Callable[[str, str], Tuple[int, str, str]]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Validate a user-supplied 0600 regular private key file and derive its public key."""
    try:
        st = os.lstat(key_path)
    except OSError as exc:
        return None, f"local private key file unavailable: {exc}"

    if stat.S_ISLNK(st.st_mode):
        return None, f"local private key file must not be a symlink: {key_path}"
    if not stat.S_ISREG(st.st_mode):
        return None, f"local private key file must be a regular file: {key_path}"

    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o077 != 0:
        return (
            None,
            f"local private key file has unsafe permissions {oct(mode)} (must not be group/world accessible): {key_path}",
        )
    if (mode & 0o400) == 0:
        return (
            None,
            f"local private key file is not owner-readable ({oct(mode)}): {key_path}",
        )

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(key_path, flags)
    except OSError as exc:
        return None, f"failed to open local private key file: {exc}"

    try:
        fst = os.fstat(fd)
        fmode = stat.S_IMODE(fst.st_mode)
        if not stat.S_ISREG(fst.st_mode) or (fmode & 0o077 != 0):
            return None, f"local private key file failed security re-check: {key_path}"
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            priv = fh.read().strip()
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"failed to read local private key file: {exc}"
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    if not priv:
        return None, f"local private key file is empty: {key_path}"

    return _derive_wg_pubkey(wg_path, priv, pubkey_runner=pubkey_runner)


def generate_wg_keypair(
    wg_path: str,
    *,
    run_cmd: CommandRunner = default_run_command,
    pubkey_runner: Optional[Callable[[str, str], Tuple[int, str, str]]] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Generate an ephemeral Curve25519 (private, public) keypair via ``wg``."""
    rc, priv_out, priv_err = run_cmd([wg_path, "genkey"], 5.0)
    if rc != 0 or not priv_out.strip():
        return None, None, priv_err.strip() or f"wg genkey failed (rc={rc})"
    priv = priv_out.strip()

    pub, pub_err = _derive_wg_pubkey(wg_path, priv, pubkey_runner=pubkey_runner)
    if not pub:
        return None, None, pub_err
    return priv, pub, None


def parse_wg_dump(stdout: str) -> Dict[str, Any]:
    """Parse tab-separated ``wg show <iface> dump`` output.

    Line 0 (interface): private-key, public-key, listen-port, fwmark
    Lines 1+ (peers): public-key, preshared-key, endpoint, allowed-ips,
                      latest-handshake, transfer-rx, transfer-tx,
                      persistent-keepalive
    """
    lines = [ln for ln in stdout.splitlines() if ln.strip()]
    if not lines:
        return {"interface": None, "peers": []}

    iface_fields = lines[0].split("\t")
    iface_info: Optional[Dict[str, Any]] = None
    if len(iface_fields) >= 4:
        try:
            listen_port: Optional[int] = int(iface_fields[2])
        except ValueError:
            listen_port = None
        iface_info = {
            "public_key": iface_fields[1],
            "listen_port": listen_port,
            "fwmark": iface_fields[3],
        }

    peers: List[Dict[str, Any]] = []
    for raw in lines[1:]:
        cols = raw.split("\t")
        if len(cols) < 8:
            continue
        try:
            latest_hs = int(cols[4])
        except ValueError:
            latest_hs = 0
        try:
            rx_bytes = int(cols[5])
        except ValueError:
            rx_bytes = 0
        try:
            tx_bytes = int(cols[6])
        except ValueError:
            tx_bytes = 0

        peers.append(
            {
                "public_key": cols[0],
                "endpoint": None if cols[2] in ("(none)", "") else cols[2],
                "allowed_ips": cols[3],
                "latest_handshake_epoch": latest_hs,
                "rx_bytes": rx_bytes,
                "tx_bytes": tx_bytes,
                "persistent_keepalive": cols[7],
            }
        )

    return {"interface": iface_info, "peers": peers}


def _send_udp_probe(target_ip: str, port: int = 51899, payload: bytes = b"ghost-deck-wg-lab") -> None:
    """Send a small local UDP datagram across the tunnel subnet to trigger handshake."""
    sock: Optional[socket.socket] = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.5)
        sock.sendto(payload, (target_ip, port))
    except OSError:
        pass
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _is_perm_error(stderr: str) -> bool:
    low = stderr.lower()
    return "operation not permitted" in low or "permission denied" in low


def _cidr_host_ip(cidr: str) -> str:
    return cidr.split("/", 1)[0].strip()


def _cidr_network(cidr: str) -> str:
    """Return canonical network CIDR string (e.g. '10.99.77.1/30' -> '10.99.77.0/30')."""
    return str(ipaddress.ip_network(cidr.strip(), strict=False))


def select_policy_rule_priority(
    existing_rules: Optional[Sequence[Dict[str, Any]]] = None,
    *,
    preferred_priority: int = DEFAULT_WG_RULE_PRIORITY,
) -> Optional[int]:
    """Select a non-conflicting ip rule priority above non-local rules and below priority 0 (local).

    Uses ``preferred_priority`` (default 5000) when no non-local rule exists at
    or below it; otherwise selects the highest available integer strictly below
    the lowest non-local rule and strictly above 0. Returns ``None`` if no such
    priority exists.
    """
    used: set[int] = set()
    non_local: List[int] = []
    for entry in existing_rules or []:
        raw_prio = entry.get("priority")
        if raw_prio is None:
            continue
        try:
            prio = int(raw_prio)
        except (TypeError, ValueError):
            continue
        used.add(prio)
        if prio > 0:
            non_local.append(prio)

    pref = int(preferred_priority)
    if non_local:
        lowest_non_local = min(non_local)
        if 0 < pref < lowest_non_local and pref not in used:
            return pref
        candidate = min(pref, lowest_non_local - 1)
    else:
        if pref > 0 and pref not in used:
            return pref
        candidate = pref

    while candidate > 0 and candidate in used:
        candidate -= 1
    return candidate if candidate > 0 else None


def default_peer_netns_name(pid: Optional[int] = None) -> str:
    """Return the default ephemeral network namespace name for local loopback mode."""
    return f"wg-lab-peer-{os.getpid() if pid is None else pid}"


def run_wireguard_stage2(
    *,
    wg_iface: str = DEFAULT_WG_IFACE,
    peer_iface: str = DEFAULT_WG_PEER_IFACE,
    local_cidr: str = DEFAULT_WG_LOCAL_CIDR,
    peer_cidr: str = DEFAULT_WG_PEER_CIDR,
    local_port: int = DEFAULT_WG_LOCAL_PORT,
    peer_port: int = DEFAULT_WG_PEER_PORT,
    route_table: int = DEFAULT_WG_ROUTE_TABLE,
    rule_priority: int = DEFAULT_WG_RULE_PRIORITY,
    peer_endpoint: Optional[str] = None,
    peer_public_key: Optional[str] = None,
    local_private_key_file: Optional[str] = None,
    peer_netns: Optional[str] = None,
    key_dir: str,
    handshake_timeout_s: float = 8.0,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    run_cmd: CommandRunner = default_run_command,
    pubkey_runner: Optional[Callable[[str, str], Tuple[int, str, str]]] = None,
    udp_probe_fn: Callable[[str, int, bytes], None] = _send_udp_probe,
    existing_rules: Optional[Sequence[Dict[str, Any]]] = None,
    registered_interfaces: Optional[List[str]] = None,
    registered_netns: Optional[List[str]] = None,
    registered_files: Optional[List[str]] = None,
    registered_ip_rules: Optional[List[Dict[str, Any]]] = None,
    registered_route_tables: Optional[List[int]] = None,
    on_plan_updated: Optional[Callable[[], None]] = None,
) -> Dict[str, Any]:
    """Bring up ephemeral ``wg-lab0`` (and optional loopback peer), verify handshake."""
    peer_endpoint = _norm_optional_str(peer_endpoint)
    peer_public_key = _norm_optional_str(peer_public_key)
    local_private_key_file = _norm_optional_str(local_private_key_file)

    peer_ok, peer_reason, peer_detail = validate_remote_peer_config(
        peer_endpoint,
        peer_public_key,
        local_private_key_file,
    )
    if not peer_ok:
        return {
            "status": "STANDBY",
            "reason": peer_reason,
            "detail": peer_detail,
            "interface": wg_iface,
            "mode": "remote_peer",
            "local_public_key": None,
            "handshake_verified": False,
            "latest_handshake_epoch": None,
            "rx_bytes": None,
            "tx_bytes": None,
            "created_interfaces": [],
            "created_netns": [],
            "key_files": [],
        }

    loopback_mode = not (peer_endpoint and peer_public_key and local_private_key_file)
    mode = "local_loopback" if loopback_mode else "remote_peer"

    ip_path = which_fn("ip")
    wg_path = which_fn("wg")
    missing = [name for name, path in (("ip", ip_path), ("wg", wg_path)) if not path]
    if missing:
        return {
            "status": "STANDBY",
            "reason": f"{STANDBY_BINARY_MISSING}:{','.join(missing)}",
            "interface": wg_iface,
            "mode": mode,
            "local_public_key": None,
            "handshake_verified": False,
            "latest_handshake_epoch": None,
            "rx_bytes": None,
            "tx_bytes": None,
            "created_interfaces": [],
            "created_netns": [],
            "key_files": [],
        }

    assert ip_path is not None and wg_path is not None
    created_ifaces: List[str] = []
    created_netns: List[str] = []
    key_files: List[str] = []

    def _track_iface(name: str) -> None:
        if name not in created_ifaces:
            created_ifaces.append(name)
        if registered_interfaces is not None and name not in registered_interfaces:
            registered_interfaces.append(name)

    def _track_netns(name: str) -> None:
        if name not in created_netns:
            created_netns.append(name)
        if registered_netns is not None and name not in registered_netns:
            registered_netns.append(name)

    def _track_file(path: str) -> None:
        if path not in key_files:
            key_files.append(path)
        if registered_files is not None and path not in registered_files:
            registered_files.append(path)

    def _track_ip_rule(rule: Dict[str, Any]) -> None:
        if registered_ip_rules is not None and rule not in registered_ip_rules:
            registered_ip_rules.append(dict(rule))

    def _track_route_table(table_id: int) -> None:
        if registered_route_tables is not None and table_id not in registered_route_tables:
            registered_route_tables.append(int(table_id))

    # 1. Load pre-registered local key file or generate ephemeral local keypair.
    if local_private_key_file is not None:
        local_pub, err = _load_local_private_key_file(
            local_private_key_file,
            wg_path,
            pubkey_runner=pubkey_runner,
        )
        if not local_pub:
            return {
                "status": "STANDBY",
                "reason": STANDBY_WG_SETUP_FAILED,
                "detail": f"local private key file validation failed: {err}",
                "interface": wg_iface,
                "mode": mode,
                "local_public_key": None,
                "handshake_verified": False,
                "latest_handshake_epoch": None,
                "rx_bytes": None,
                "tx_bytes": None,
                "created_interfaces": created_ifaces,
                "created_netns": created_netns,
                "key_files": key_files,
            }
        local_key_path = local_private_key_file
    else:
        local_priv, local_pub, err = generate_wg_keypair(
            wg_path, run_cmd=run_cmd, pubkey_runner=pubkey_runner
        )
        if not local_priv or not local_pub:
            return {
                "status": "STANDBY",
                "reason": STANDBY_WG_SETUP_FAILED,
                "detail": f"local keygen failed: {err}",
                "interface": wg_iface,
                "mode": mode,
                "local_public_key": None,
                "handshake_verified": False,
                "latest_handshake_epoch": None,
                "rx_bytes": None,
                "tx_bytes": None,
                "created_interfaces": created_ifaces,
                "created_netns": created_netns,
                "key_files": key_files,
            }

        local_key_path = os.path.join(key_dir, f"{wg_iface}.key")
        _write_secret_file(local_key_path, local_priv)
        _track_file(local_key_path)

    effective_peer_pub = peer_public_key
    effective_peer_endpoint = peer_endpoint
    effective_peer_netns: Optional[str] = None
    peer_key_path: Optional[str] = None

    if loopback_mode:
        peer_priv, gen_peer_pub, perr = generate_wg_keypair(
            wg_path, run_cmd=run_cmd, pubkey_runner=pubkey_runner
        )
        if not peer_priv or not gen_peer_pub:
            return {
                "status": "STANDBY",
                "reason": STANDBY_WG_SETUP_FAILED,
                "detail": f"loopback peer keygen failed: {perr}",
                "interface": wg_iface,
                "mode": "local_loopback",
                "local_public_key": local_pub,
                "handshake_verified": False,
                "latest_handshake_epoch": None,
                "rx_bytes": None,
                "tx_bytes": None,
                "created_interfaces": created_ifaces,
                "created_netns": created_netns,
                "key_files": key_files,
            }
        peer_key_path = os.path.join(key_dir, f"{peer_iface}.key")
        _write_secret_file(peer_key_path, peer_priv)
        _track_file(peer_key_path)
        effective_peer_pub = gen_peer_pub
        effective_peer_endpoint = f"127.0.0.1:{peer_port}"
        effective_peer_netns = peer_netns or default_peer_netns_name()

    assert effective_peer_pub is not None and effective_peer_endpoint is not None
    local_ip = _cidr_host_ip(local_cidr)
    peer_ip = _cidr_host_ip(peer_cidr)

    try:
        tunnel_subnet = _cidr_network(local_cidr)
    except ValueError as exc:
        return {
            "status": "STANDBY",
            "reason": STANDBY_WG_SETUP_FAILED,
            "detail": f"invalid local_cidr {local_cidr!r}: {exc}",
            "interface": wg_iface,
            "mode": mode,
            "local_public_key": local_pub,
            "handshake_verified": False,
            "latest_handshake_epoch": None,
            "rx_bytes": None,
            "tx_bytes": None,
            "created_interfaces": created_ifaces,
            "created_netns": created_netns,
            "key_files": key_files,
        }

    # Resolve non-conflicting ip rule priority above Android netd rules and below priority 0 (local).
    observed_rules: Sequence[Dict[str, Any]]
    if existing_rules is not None:
        observed_rules = existing_rules
    else:
        rule_rc, rule_out, _ = run_cmd([ip_path, "rule", "show"], 5.0)
        observed_rules = parse_ip_rules(rule_out) if rule_rc == 0 else []

    selected_priority = select_policy_rule_priority(
        observed_rules,
        preferred_priority=rule_priority,
    )
    if selected_priority is None:
        return {
            "status": "STANDBY",
            "reason": STANDBY_WG_SETUP_FAILED,
            "detail": "no non-conflicting ip rule priority available between 0 (local) and existing non-local rules",
            "interface": wg_iface,
            "mode": mode,
            "local_public_key": local_pub,
            "handshake_verified": False,
            "latest_handshake_epoch": None,
            "rx_bytes": None,
            "tx_bytes": None,
            "created_interfaces": created_ifaces,
            "created_netns": created_netns,
            "key_files": key_files,
        }

    effective_route_table = int(route_table)
    planned_policy_rule: Dict[str, Any] = {
        "priority": selected_priority,
        "to": tunnel_subnet,
        "table": effective_route_table,
    }

    # 2. Create ephemeral peer netns (in loopback mode) and configure WireGuard interfaces.
    setup_cmds: List[Tuple[str, List[str]]] = []
    if loopback_mode and effective_peer_netns:
        setup_cmds.append(("add_netns", [ip_path, "netns", "add", effective_peer_netns]))

    setup_cmds.extend(
        [
            ("create_wg0", [ip_path, "link", "add", "dev", wg_iface, "type", "wireguard"]),
            ("addr_wg0", [ip_path, "addr", "add", local_cidr, "dev", wg_iface]),
            (
                "cfg_wg0",
                [
                    wg_path,
                    "set",
                    wg_iface,
                    "listen-port",
                    str(local_port),
                    "private-key",
                    local_key_path,
                    "peer",
                    effective_peer_pub,
                    "allowed-ips",
                    f"{peer_ip}/32",
                    "endpoint",
                    effective_peer_endpoint,
                ],
            ),
            ("up_wg0", [ip_path, "link", "set", "up", "dev", wg_iface]),
            (
                "route_wg0",
                [
                    ip_path,
                    "route",
                    "replace",
                    tunnel_subnet,
                    "dev",
                    wg_iface,
                    "table",
                    str(effective_route_table),
                ],
            ),
            (
                "rule_wg0",
                [
                    ip_path,
                    "rule",
                    "add",
                    "pref",
                    str(selected_priority),
                    "to",
                    tunnel_subnet,
                    "lookup",
                    str(effective_route_table),
                ],
            ),
        ]
    )

    if loopback_mode and peer_key_path and effective_peer_netns:
        # Create wg-lab1 in the root namespace so its encrypted UDP tunnel socket
        # stays bound to 127.0.0.1:<peer_port> in the root namespace, then move
        # the interface into the ephemeral peer namespace so 10.99.77.2 does not
        # short-circuit via the host local routing table on lo.
        setup_cmds.extend(
            [
                ("create_wg1", [ip_path, "link", "add", "dev", peer_iface, "type", "wireguard"]),
                (
                    "move_wg1",
                    [ip_path, "link", "set", peer_iface, "netns", effective_peer_netns],
                ),
                (
                    "addr_wg1",
                    [
                        ip_path,
                        "netns",
                        "exec",
                        effective_peer_netns,
                        ip_path,
                        "addr",
                        "add",
                        peer_cidr,
                        "dev",
                        peer_iface,
                    ],
                ),
                (
                    "cfg_wg1",
                    [
                        ip_path,
                        "netns",
                        "exec",
                        effective_peer_netns,
                        wg_path,
                        "set",
                        peer_iface,
                        "listen-port",
                        str(peer_port),
                        "private-key",
                        peer_key_path,
                        "peer",
                        local_pub,
                        "allowed-ips",
                        f"{local_ip}/32",
                        "endpoint",
                        f"127.0.0.1:{local_port}",
                    ],
                ),
                (
                    "up_wg1",
                    [
                        ip_path,
                        "netns",
                        "exec",
                        effective_peer_netns,
                        ip_path,
                        "link",
                        "set",
                        "up",
                        "dev",
                        peer_iface,
                    ],
                ),
            ]
        )

    # Register planned policy rule and dedicated routing table in TeardownPlan
    # before executing setup commands so crash/SIGKILL watchdog teardown always cleans them up.
    _track_ip_rule(planned_policy_rule)
    _track_route_table(effective_route_table)
    if on_plan_updated is not None:
        on_plan_updated()

    for step, cmd in setup_cmds:
        if step == "create_wg0":
            _track_iface(wg_iface)
        elif step == "create_wg1":
            _track_iface(peer_iface)
        rc, _, stderr = run_cmd(cmd, 5.0)
        if step == "add_netns" and rc == 0 and effective_peer_netns:
            _track_netns(effective_peer_netns)
        if rc != 0:
            if step == "add_netns":
                return {
                    "status": "STANDBY",
                    "reason": STANDBY_NETNS_UNAVAILABLE,
                    "detail": (
                        f"step {step} failed (rc={rc}): {stderr.strip()[:256]}; "
                        "network namespace isolation is unavailable in this environment — "
                        "pass --peer-endpoint, --peer-public-key, and --wg-private-key-file to verify against an external peer"
                    ),
                    "interface": wg_iface,
                    "mode": "local_loopback",
                    "local_public_key": local_pub,
                    "handshake_verified": False,
                    "latest_handshake_epoch": None,
                    "rx_bytes": None,
                    "tx_bytes": None,
                    "created_interfaces": created_ifaces,
                    "created_netns": created_netns,
                    "key_files": key_files,
                }
            reason = (
                STANDBY_PERMISSION_DENIED if _is_perm_error(stderr) else STANDBY_WG_SETUP_FAILED
            )
            return {
                "status": "STANDBY",
                "reason": reason,
                "detail": f"step {step} failed (rc={rc}): {stderr.strip()[:256]}",
                "interface": wg_iface,
                "mode": mode,
                "local_public_key": local_pub,
                "handshake_verified": False,
                "latest_handshake_epoch": None,
                "rx_bytes": None,
                "tx_bytes": None,
                "created_interfaces": created_ifaces,
                "created_netns": created_netns,
                "key_files": key_files,
            }

    # 3. Trigger real handshake and poll kernel counters via `wg show <iface> dump`.
    deadline = time.monotonic() + max(0.2, float(handshake_timeout_s))
    last_dump: Dict[str, Any] = {"interface": None, "peers": []}
    matched_peer: Optional[Dict[str, Any]] = None

    while True:
        udp_probe_fn(peer_ip, 51899, b"ghost-deck-wg-lab-probe")
        rc, out, _ = run_cmd([wg_path, "show", wg_iface, "dump"], 5.0)
        if rc == 0:
            last_dump = parse_wg_dump(out)
            for peer in last_dump["peers"]:
                if (
                    peer.get("latest_handshake_epoch", 0) > 0
                    and peer.get("rx_bytes", 0) > 0
                    and peer.get("tx_bytes", 0) > 0
                ):
                    matched_peer = peer
                    break
        if matched_peer is not None or time.monotonic() >= deadline:
            break
        time.sleep(0.2)

    if matched_peer is None:
        first_peer = last_dump["peers"][0] if last_dump["peers"] else None
        return {
            "status": "STANDBY",
            "reason": STANDBY_HANDSHAKE_TIMEOUT,
            "detail": f"no completed handshake with non-zero rx/tx counters within {handshake_timeout_s}s",
            "interface": wg_iface,
            "mode": mode,
            "local_public_key": local_pub,
            "handshake_verified": False,
            "latest_handshake_epoch": (
                first_peer["latest_handshake_epoch"] if first_peer else None
            ),
            "rx_bytes": first_peer["rx_bytes"] if first_peer else None,
            "tx_bytes": first_peer["tx_bytes"] if first_peer else None,
            "created_interfaces": created_ifaces,
            "created_netns": created_netns,
            "key_files": key_files,
        }

    return {
        "status": "VERIFIED",
        "reason": "OK",
        "detail": "real WireGuard handshake completed with non-zero kernel RX/TX counters",
        "interface": wg_iface,
        "mode": mode,
        "local_public_key": local_pub,
        "local_cidr": local_cidr,
        "peer_endpoint": matched_peer.get("endpoint"),
        "peer_netns": effective_peer_netns,
        "policy_rule": planned_policy_rule,
        "route_table": effective_route_table,
        "handshake_verified": True,
        "latest_handshake_epoch": matched_peer["latest_handshake_epoch"],
        "rx_bytes": matched_peer["rx_bytes"],
        "tx_bytes": matched_peer["tx_bytes"],
        "created_interfaces": created_ifaces,
        "created_netns": created_netns,
        "key_files": key_files,
    }
