# Ghost Deck Lab Spike: Two-Stage WireGuard, TUN, and HTB QoS Probe

## Purpose

The running `3.18.140-lineageos-gf21bb40e154a` kernel on TB-X704V includes
in-kernel support for WireGuard, TUN/TAP, Linux bridge, `iptables`/`IP_NF_*`,
and `qdisc`/HTB without a kernel rebuild (`MODULES`, `NF_TABLES`, `VETH`, and
`VXLAN` are disabled).

`deck/lab/net_mesh_probe/` is an isolated, stdlib-only two-stage lab package
that validates chroot compatibility with Android `netd` and quantifies HTB
control-plane latency isolation before modifying any production networking code
(`deck/rndis_keep.py`, `boot/99-deck.sh`, `deck/deck_server.py`,
`deck/deck_watchdog.sh`, or `/dev/diag`).

## Safety & Opt-In Guardrails

- **Stage 1 is strictly read-only**: Checks `/dev/net/tun` node presence and
  permissions, WireGuard generic netlink family visibility, `ip`/`tc`/`wg`/`bridge`
  binary availability, `ip rule`/`ip route` tables from Android `netd`, and
  `tc qdisc show` output without mutating any interface.
- **Dual opt-in for Stage 2**: Requires BOTH `DECK_LAB_NET_MESH_PROBE=1` AND
  `--stage2-active`, plus a mandatory bounded deadman duration (`1..300s`,
  default `60s`).
- **Single-instance lock**: Uses `LabInstanceLock` on
  `/data/local/lab/net_mesh_probe/net_mesh_probe.lock`; exits cleanly with
  `STANDBY` (`STANDBY_LOCK_CONTENDED`) if another run is active.
- **Interface protection**: Temporary HTB qdiscs target `wg-lab0` by default.
  `wlan*` and `rmnet_data*`/`rmnet*` are always forbidden. `rndis0` is blocked
  unless `--allow-rndis-qdisc` is explicitly passed.
- **Deterministic self-healing teardown**: Uses `atexit`, `SIGINT`/`SIGTERM`
  handlers, and a detached deadman watchdog subprocess (`start_new_session=True`)
  that deletes `wg-lab0`/`wg-lab1`, removes temporary HTB qdiscs, restores the
  pre-test qdisc on persistent interfaces, and unlinks `0600` ephemeral keys
  even if the parent process crashes.
- **Kernel constraints**: Never uses `veth`, `vxlan`, `nftables`, or loadable
  kernel modules.
- **ZERO-MOCK & OFFLINE-FIRST**: Never fabricates handshake timestamps, packet
  counters, RTT measurements, or qdisc stats; zero external network calls.
- **Bounded logs**: Persists reports and assumption statuses via
  `RotatingJsonlWriter` under `/data/local/lab/net_mesh_probe/` (default 10 MiB cap).

## Usage

### Stage 1 (Read-Only Capability Audit)

```sh
python3 -m deck.lab.net_mesh_probe --json
# or directly inside the Ubuntu 22.04 chroot:
python3 /root/deck/lab/net_mesh_probe/probe.py --json
```

### Stage 2 (Opt-In WireGuard + HTB QoS Verification)

```sh
# Local loopback WireGuard handshake + HTB benchmark on wg-lab0 (60s deadman):
DECK_LAB_NET_MESH_PROBE=1 python3 -m deck.lab.net_mesh_probe \
  --stage2-active --duration 60 \
  --control-url http://127.0.0.1:8400/api/meta \
  --bulk-url http://127.0.0.1:8400/api/export/wifi --json
```

## Unverified Hardware Assumptions

Until executed on real TB-X704V hardware inside the Ubuntu 22.04 chroot:

1. Whether Android `netd` overwrites or purges chroot-created `wg-lab0`
   interfaces, routes, or `tc qdisc` hierarchies during Wi-Fi or USB state
   transitions.
2. Whether `/dev/net/tun` exists with accessible major/minor device numbers
   (`10:200`) inside `$CH/dev` after `boot/99-deck.sh` bind-mounts `/dev`.
3. Whether `wireguard-tools` (`wg`), `iproute2` (`ip`, `tc`, `bridge`), and
   HTB `tc` schedulers are installed in the Ubuntu 22.04 chroot image and
   compatible with kernel `3.18.140`.

## Graduation Criteria

Do **not** modify production `deck/rndis_keep.py`, `boot/99-deck.sh`,
`deck/deck_server.py`, `deck/rf_collector.py`, or `deck/index.html` until:

1. Stage 2 passes a 30-minute soak test on TB-X704V with zero Android `netd`
   route or qdisc resets.
2. HTB shaping keeps `:8400` control endpoint p95 latency under 100 ms during
   sustained `/ring/` bulk downloads.
3. Cold-reboot test confirms clean state recovery with zero boot-time impact on
   `boot/99-deck.sh` or `deck_watchdog.sh`.
