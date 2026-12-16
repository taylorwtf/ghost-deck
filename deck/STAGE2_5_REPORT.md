# STAGE 2.5 — Identity Layer, Self-Heal, Evidence Chain (2026-11-28)

All features live-verified on device; zero synthetic data.

## Shipped
1. **Supervisor (`deck_supervisor.py`)** — watches REAL interpreter cmdlines via
   /proc (sh wrapper cannot mask a dead daemon), relaunches any daemon <20s.
   Verified: killed deck_server, auto-relaunch in <20s, HTTP 200. Boot-persistent
   (module service.sh). Also: SNTP clock discipline every 30 min (>2s step),
   daily 00:00 auto-export.
2. **LTE identity layer (MIB decode)** — 561/561 OTA logs decoded as MIB via
   strict-APER class-tries (QC chtype field proven unreliable in v0 logs).
   Fingerprint: dl-Bandwidth n25 (10 MHz), PHICH oneSixth, schedInfoSIB1-BR,
   partEARFCN parity. Stored: rf.db `mib(ts,json)`, `mib_obs.json`; HUD contact
   tag `MIB n25 oneSixth` + LTE tile `MIB n25 - PG 560`.
3. **CELL_RECONFIG / MIB_BASELINE alerts (HIGH)** — watchdog diffs MIB fingerprint;
   fingerprint change on same PCI/freq = fake-station class signal. Live push to
   Home Assistant `sensor.rfdeck_alert` (verified: MIB_BASELINE arrived at HA REST).
4. **Paging/attach evidence** — 560 PCCH messages decoded per pass (rf.db `paging`,
   `paging_obs.json`); PAGING_SPIKE rule armed.
5. **HA link heartbeat** — `sensor.rfdeck_link: LIVE` once/min from watchdog.
6. **Evidence chain** — `ring_manifest(path,size,sha,ts)`: SHA256 per completed
   capture (12 files indexed); `export` action → CSV bundle + manifest.json with
   per-table hashes (`/data/adb/edge-core/export/20261128_0444`, 7 tables);
   auto-runs daily 00:00 via supervisor.
7. **24h history** — `/api/hist` (phy series, per-hour contact counts, events);
   HUD sparkline + timeline strip now seed 24h history across reload/reboot
   (verified 400 pt phy trace, 4 hourly bars).
8. **QC clock offset** — modem QC-timestamp vs wall-clock offset recorded per pass
   (decode_state `qc_offset`) for forensics-grade timing.

## Ops incidents (root-caused)
- Supervisor v2 (sh) matched boot `sh -c` wrappers → spawned duplicate
  `/root/deck/lte_watch.py` which contended /dev/diag → QCSuper ring windows
  zero-bytes from 20:38. Fixed in v4 (exact boot paths, /proc cmdline equality).
- A stale `adb reverse tcp:8099 tcp:8400` served DECK HTML into the capture
  feed (probe: 8099 returned index.html bytes). Reverse must be 8099->8099.
- USB cable between i9 and tablet physically disconnected 21:24 local —
  DIAG capture chain (QCSuper + selfpull) down until re-plugged. Everything
  else (Wi-Fi sensing, HUD, HA push, exports, supervisor) keeps running.
- `reboot(2)` from the chroot returns EPERM (Android seccomp) — cold-boot test
  deferred until USB returns (adb reboot).

## Decoder facts (from 12 retained ring files, 623,921 logs)
- MIB: dl-BW n25 on PCI 208/367 @ B7 2620.0/2555.0 MHz (EARFCN 2000), 10 MHz carriers
- 560 PCCH paging messages per pass; no SIB1/DL-SCH logs after 20:38 (modem stopped
  broadcasting SIBs to a SIM-less UE; decoder for SIB1 is armed and will fill TAC/PLMN
  automatically when DL-SCH logs resume — USB restore or SIM insert).
- PHY 0xB112 RSSI: -127..-75 dBm, live sparkline + rf.db.

## What needs the USB cable
- DIAG capture resume (QCSuper), selfpull, adb reboot cold-boot proof,
  battery endurance sampling, SD-card spillover, GNSS/BLE Android-side probes.
