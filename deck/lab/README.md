# Ghost-Deck Lab Spike: Isolated LAN UDP Beacon & HTTP Delta-Sync Swarm

This directory contains an isolated experimental R&D spike for multi-tablet RF sensing swarm discovery and cross-node RSSI delta correlation over a standard local Wi-Fi LAN or mobile hotspot.

## Strict Isolation

All spike code, configuration, and sidecar state live strictly under `deck/lab/`:

- `deck/lab/swarm_node.py` — isolated LAN UDP beacon + authenticated HTTP delta-sync daemon.
- `deck/lab/p2p_probe.py` — standalone hardware feasibility probe for Wi-Fi Direct / ad-hoc P2P coexistence with `wpa_supplicant` `SCAN_RESULTS` polling on TB-X704V.
- `deck/lab/swarm_lab.db` — sidecar SQLite WAL database (runtime-generated, gitignored).
- `deck/lab/swarm_status.json` — atomic JSON status summary (runtime-generated, gitignored).

Production daemons and files are **untouched**:
- `deck/deck_server.py` (port `:8400`)
- `deck/rf_collector.py` (`rf.db` is opened strictly in read-only SQLite URI mode `mode=ro`)
- `deck/deck_watchdog.sh` and `deck/deck_supervisor.py`
- `deck/rndis_keep.py`
- `deck/amap_es56.js` and `deck/index.html`

## Architecture

1. **Deterministic Node ID**: Derived from `/sys/devices/soc0/serial_number`, `/etc/machine-id`, `/sys/class/net/wlan0/address`, or `/proc/cpuinfo` serial (hashed via SHA-256 to `node-<12hex>`), with an explicit `--node-id` / `SWARM_NODE_ID` override for local dual-process testing.
2. **UDP Presence Beacons (default UDP `8410`)**: Lightweight JSON beacons carrying `node_id`, `http_port`, local clock metadata (`qc_offset` from `decode_state.json`, SNTP status from `deck.log`), and current `rf.db` Wi-Fi/LTE watermarks.
3. **Authenticated HTTP Delta-Sync (default TCP `8411`)**:
   - Fail-closed startup: refuses to start unless a pre-provisioned shared lab bearer token is supplied via `SWARM_AUTH_TOKEN`, `--token`, or a readable non-empty `--token-file`.
   - All routes (`/lab/swarm/delta`, `/lab/swarm/status`, `/lab/swarm/health`) require `Authorization: Bearer <token>` verified via constant-time `hmac.compare_digest` and return HTTP `401` otherwise.
   - Reads real Wi-Fi sightings (`wifi`, `rssi_hist`) and LTE sightings (`cells`, `phy`, `mib`) from `rf.db` in read-only WAL mode and returns incremental deltas since `since_wifi` and `since_lte`.
4. **Timestamp Alignment & Skew Flagging**: Attaches `qc_offset` and local SNTP discipline status to every delta batch. Computes inter-node wall-clock skew on ingest and flags sightings whose skew exceeds `--skew-threshold` (default `2.0s`).
5. **Cross-Node RSSI Delta Correlation & ZERO-MOCK `STANDBY`**:
   - Computes `rssi_delta = rssi_local - rssi_peer` for overlapping Wi-Fi BSSIDs and LTE PCIs seen within `--alignment-window` (default `60.0s`).
   - When zero active peers exist, reports `"state": "STANDBY"` with empty `active_peers` and `rssi_deltas` and never fabricates peers or readings.
   - Automatically expires absent peers after `--peer-ttl` (default `15.0s`) while preserving per-peer sync watermarks for seamless catch-up on reconnect.

## Usage

### Provisioning a shared lab token (on both tablets)

```sh
python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > /root/deck/lab/swarm_token
chmod 600 /root/deck/lab/swarm_token
# Copy the exact same swarm_token file to the peer tablet
```

### Running on two tablets on the same LAN / hotspot

```sh
python3 -u /root/deck/lab/swarm_node.py \
  --bind-host 0.0.0.0 \
  --udp-port 8410 \
  --http-port 8411 \
  --token-file /root/deck/lab/swarm_token \
  --rf-db /root/deck/rf.db \
  --print-status
```

### Running two isolated local processes for verification

```sh
# Node A
python3 -u deck/lab/swarm_node.py \
  --node-id node-alpha \
  --bind-host 127.0.0.1 --advertise-host 127.0.0.1 \
  --udp-port 18410 --http-port 18411 \
  --beacon-targets 127.0.0.1:18420 \
  --token lab-shared-secret \
  --rf-db /tmp/node_a_rf.db \
  --state-db /tmp/node_a_lab.db \
  --status-file /tmp/node_a_status.json

# Node B
python3 -u deck/lab/swarm_node.py \
  --node-id node-beta \
  --bind-host 127.0.0.1 --advertise-host 127.0.0.1 \
  --udp-port 18420 --http-port 18421 \
  --beacon-targets 127.0.0.1:18410 \
  --token lab-shared-secret \
  --rf-db /tmp/node_b_rf.db \
  --state-db /tmp/node_b_lab.db \
  --status-file /tmp/node_b_status.json
```

### Running the Wi-Fi Direct / ad-hoc P2P hardware feasibility probe (TB-X704V)

```sh
# Passive inspection (safe anywhere; reports STANDBY off-device)
python3 deck/lab/p2p_probe.py

# On-device active coexistence check (TB-X704V only)
python3 deck/lab/p2p_probe.py --active-p2p-test
```

## Graduation Criteria for Production Promotion

Before promoting swarm functionality into `deck/rf_collector.py`, `deck/deck_server.py`, or `deck/amap_es56.js`, all of the following criteria must be met and documented:

1. **24-hour two-tablet soak test**: Two TB-X704V tablets running `deck/lab/swarm_node.py` continuously for 24 hours on a shared local LAN/hotspot with zero `wpa_supplicant` `SCAN_RESULTS` regressions, zero `rf.db` SQLite lock failures, and zero `deck_watchdog.sh` / `deck_supervisor.py` restarts.
2. **Clock skew verification**: Inter-node clock skew verified under `2.0` seconds across the soak window using `deck_supervisor.py` SNTP discipline and `lte_decode.py` `qc_offset` tracking.
3. **Real-signal RF correlation verification**: Verified cross-node RSSI delta (`rssi_local - rssi_peer`) accuracy on real overlapping Wi-Fi BSSIDs and LTE PCIs captured on physical tablets.
4. **Hardware probe gate for P2P (if non-LAN transport is desired)**: `deck/lab/p2p_probe.py --active-p2p-test` must pass on TB-X704V confirming `P2P_FIND` does not interrupt `wpa_supplicant` scanning; otherwise remain strictly on standard LAN/hotspot UDP broadcast.
5. **Security & API approval**: Explicit operator approval to expose authenticated `/api/swarm` endpoints in `deck/deck_server.py` under the existing fail-closed bearer token model, with dedicated regression tests before any HUD (`deck/amap_es56.js`, `deck/index.html`) integration.
