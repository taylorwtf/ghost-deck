<div align="center">

```
 ██████╗ ██╗  ██╗ ██████╗ ███████╗████████╗    ██████╗ ███████╗ ██████╗██╗  ██╗
██╔════╝ ██║  ██║██╔═══██╗██╔════╝╚══██╔══╝    ██╔══██╗██╔════╝██╔════╝██║ ██╔╝
██║  ███╗███████║██║   ██║███████╗   ██║       ██║  ██║█████╗  ██║     █████╔╝
██║   ██║██╔══██║██║   ██║╚════██║   ██║       ██║  ██║██╔══╝  ██║     ██╔═██╗
╚██████╔╝██║  ██║╚██████╔╝███████║   ██║       ██████╔╝███████╗╚██████╗██║  ██╗
 ╚═════╝ ╚═╝  ╚═╝ ╚═════╝ ╚══════╝   ╚═╝       ╚═════╝ ╚══════╝ ╚═════╝╚═╝  ╚═╝
```

### AN AUTONOMOUS RF / LTE RECONNAISSANCE NODE
### BUILT FROM A DEAD ANDROID TABLET

`Lenovo Tab 4 10 Plus`  ·  `LineageOS 18.1`  ·  `Magisk 27.0`  ·  `Ubuntu 22.04 chroot`

*No laptop tether. No cloud. No SIM required.*

</div>

---

## What this is

A Lenovo Tab 4 10 Plus that boots straight into a self-healing sensing stack. The tablet's Qualcomm
modem exposes its **DIAG** port over USB; this project captures and decodes live LTE signalling,
fuses it with wifi / BLE / GNSS telemetry, and serves a brutalist **situational-deck UI** to anything
on the LAN. Kill any daemon and it returns within twenty seconds. Pull the power and the whole node
rebuilds itself on the next boot with zero manual steps.

Everything here is what actually runs on the device. If you are repurposing old Android hardware into
a Linux sensing node, the recovery notes in [`docs/reconstruction.md`](docs/reconstruction.md) are the
point of this repo — they capture every failure mode we hit and the exact fix for each.

**Operating rules.** This stack runs on three non-negotiables:

| Rule | Meaning |
|---|---|
| **ZERO-MOCK** | Every value is measured or explicitly reported `STANDBY`. Nothing is invented. |
| **OFFLINE-FIRST** | No external network calls. Fonts, assets, and logic all ship on-device. |
| **SELF-HEALING** | A dead daemon is relaunched automatically; mounts are re-prepared every boot. |

---

## Hardware

| Component | Detail |
|---|---|
| Device | Lenovo Tab 4 10 Plus — `TB-X704F` / `TB-X704V` |
| SoC | Snapdragon 636 (MSM8953 family), arm64 |
| Radio | Qualcomm modem, DIAG exposed over USB |
| Sensing | wifi scan · BLE scan · GNSS · modem telemetry · LTE signalling |
| Power | USB-C (boot hook raises input current limit for sustained capture) |

Any `TB-X704`-family tablet works. The boot artifacts in `boot/` are device-specific (fstab paths,
partition names) — audit them before transplanting to other hardware.

---

## Architecture

```
┌──────────────────────────────────────────────────────────────────┐
│  ANDROID HOST                                                    │
│  LineageOS 18.1 (Android 11)  +  Magisk 27.0 root                │
│                                                                  │
│   /data/adb/service.d/99-deck.sh      <- boot hook               │
│     1. prepare chroot mounts   (proc · /dev · devpts · sockets)  │
│     2. supervise watchdog       (relaunch if dead, every 20 s)   │
├──────────────────────────────────────────────────────────────────┤
│  CHROOT   /data/local/linux      Ubuntu 22.04 arm64              │
│                                                                  │
│   deck_watchdog.sh  ──>  python3 daemons from /root/deck         │
│                                                                  │
│     nginx-light      :8443   TLS 1.2+ proxy -> 127.0.0.1:8400    │
│     deck_server      :8400   deck UI + API (127.0.0.1 loopback)  │
│     qcsuper          :9999   LTE DIAG capture (pcap / dlf)       │
│     sshd             :2222   key-auth shell                      │
│     rf_collector / rf_watchdog / lte_decode / gnss / modem ...   │
└──────────────────────────────────────────────────────────────────┘
```

The Android side owns **boot and recovery**. The chroot owns **sensing**. They never cross-depend at
runtime — the chroot can be wiped and rebuilt while Android stays intact, and vice versa.

---

## The stack

Every daemon below runs inside the chroot and is supervised. Use `deck/deck_cycle.py` to restart
things — never bare `kill` / `pgrep`.

| Component | Role |
|---|---|
| `deck_server.py` | Telemetry web server. Bound to `127.0.0.1:8400` behind the TLS proxy (also reachable locally by the Chrome 56 kiosk); serves the deck UI, `/api/stage2`, CSV + GeoJSON export, and baseline reset with `Secure` cookies, HSTS, and per-request nonce CSP. |
| `deck/tls/nginx-deck.conf` | Lightweight `nginx-light` TLS 1.2+ reverse proxy config on `:8443` forwarding LAN HTTPS and `wss://` upgrades to `127.0.0.1:8400` with `X-Forwarded-Proto: https`. Supervised with root-ownership trust checks alongside Python daemons; offline self-signed certs generated via `deck/tls/gen_self_signed_cert.sh`. |
| `rf_collector.py` | Fusion collector. Wifi / BLE / GNSS scans and LTE state land in a SQLite WAL database (`rf.db`). Absent sensors report `STANDBY`. |
| `rf_watchdog.py` | Alert engine. `NEW_BSSID` / `EVIL_TWIN` / `OPEN_CIPHER` detection armed on the live feeds. |
| `lte_watch.py` | LTE supervisor. Holds sole ownership of `/dev/diag`, launches qcsuper, enforces the ring-buffer cap. |
| `qcsuper` | Vendored upstream tool. Captures DIAG traffic into rolling pcap + DLF ring files. |
| `lte_decode.py` | Decodes DLF captures into SIB1 cell facts (MCC / MNC / TAC / cells) and writes them to `rf.db`. |
| `modem_log.py` | Deep modem telemetry logger. |
| `gnss_log.py` | Continuous GNSS position logger. |
| `sensor_daemon.py` | Capability-gated presence/motion/light logger. Reads `/dev/input/event*` and writes 1 Hz JSONL ticks to `/data/local/sensors.jsonl` (`flock`-guarded). |
| `scout_ingest.py` | Pull-based wireless ADB Scout collector. Polls `dumpsys telephony.registry` and `dumpsys location` into `rf.db` (`cells`, `gnss`, `events`) and rotating `scout.jsonl`. |
| `rndis_keep.py` / `rndis_keep.sh` | USB RNDIS (`rndis0`) link and IPv4 (`10.77.77.2/24`) keepalive across USB re-enumeration storms (`flock`-guarded). |
| `talk_ptt.py` | Push-to-talk. |
| `usb_pull.py` | Pulls ring captures off a tethered host into the deck. |
| `deck_supervisor.py` / `deck_cycle.py` | Lifecycle management and tiered battery load shedding (`<15%` sleeps screen & force-stops `com.local.deckkiosk`; `<8%` stops `lte_decode.py`, `modem_log.py`, `gnss_log.py`, `talk_ptt.py`; `>=22%` restores both). Shed state lives strictly in memory so reboots re-evaluate live battery capacity from `/sys/class/power_supply/battery/capacity` (bind-mounted by `boot/99-deck.sh`, configurable via `DECK_BATTERY_CAPACITY_PATH`). |
| `deck_watchdog.sh` | Emergency shell fallback supervisor — relaunches missing daemons and kiosk every 20 s. Note: tiered battery load shedding requires `deck_supervisor.py`. |
| `rfdb_fleet.py` | Multi-node `rf.db` provenance schema migration and fleet helpers (`tb-x704v`, `i9-com3`, etc.). |
| `state_io.py` | Stdlib-only atomic JSON state writer (PID-qualified temp + `fsync` + `os.replace`) and size-bounded rotating JSONL writer. |
| `trusted_io.py` | Shell-to-root trust-boundary validator for root-owned `rf_state.json` sidecar reads. |
| `deck/lab/` | Isolated, opt-in R&D lab spikes gated from production until graduation criteria pass: **Moonshot** (`vault_sentinel/`, `chronometer/`, `optical_probe/`, `sensor_probe/`, `ultrasonic_modem/`, `rtl_sdr/`, `gnss_probe/`, `modem_ctrl_probe/`), **RF mapping** (`rfmap/`, `rf_room_map.py`, `wifi_motion_lab.py`, `wifi_monitor_probe.py`, `wifi_phy_probe.py`, `lte_phy_tap.py`, `standalone_diag_probe.py`), **Kernel/Mainline** (`kernel_tier1/`, `mainline_probe/`), **Power** (`power_profile/`), and **Mesh** (`net_mesh_probe/`). |

---

## The deck UI

A single-file offline web app (`deck/index.html`) served locally at `http://127.0.0.1:8400/` for
the on-device Chrome 56 kiosk WebView and over LAN HTTPS at `https://<tablet>:8443/` via the chroot
`nginx-light` TLS reverse proxy. Built to a strict **Chrome 56 ES5/CSS baseline** (strict ES5
JavaScript, flexbox layout without CSS `gap` or grid, zero gradients, and local JetBrains Mono
`woff2` assets) so it renders identically on the kiosk WebView with the WAN down.

The primary `01 HUD` view is anchored by the **LIVE RF SPECTRUM & EMITTER SCOPE** (`700 MHz –
5.88 GHz` real-time carrier lock canvas and activity timeline) above an estate telemetry bar and a
three-column tactical console: live contacts table, the reactive **Operator Dock** (`OP · RECON01`,
2D canvas rig with hot-swap roster and optional Grok Studio drawer), and the `0xB112` PHY
oscilloscope + anomaly stream. A global **Time Machine** scrubber supports `LIVE` monitoring or
24-hour replay, alongside Contact Dossier, Contact Search, and Shift Report overlays.

| Tab | Contents |
|---|---|
| **01 HUD** | **LIVE RF SPECTRUM & EMITTER SCOPE**, estate bar, live contacts table, reactive **Operator Dock**, `0xB112` PHY oscilloscope, and anomaly stream |
| **02 WI-FI** | 6-hour airspace occupancy heatmap, sensor status cards, device fingerprints, and live Wi-Fi BSS observations table |
| **03 LTE** | Decoded DIAG-sourced cells, rolling capture ring files, 24h `0xB112` PHY RSSI chart, decode stats, and Modem Truth Ledger (24h cell timeline & SIM honesty) |
| **04 ALERTS** | Armed watchdog rules, Home Assistant bridge status, and severity/rule/timestamped alert stream |
| **05 FX** | Forensics: 60-min Band Waterfall, 7×24 Presence Heat, Capture Evidence export (CSV + SHA-256 manifest), export bundles, and Provenance Vault |
| **06 FIELD** | Field provenance (GNSS honesty + evidence counts) and 24h log-frequency × time spectrum waterfall with `WI-FI` / `LTE` / `EVENTS` / `WATCH` toggles |
| **07 PRES** | Presence overview, 24h rhythm grid, and labeled Presence Ledger (who · when · how long) |
| **08 GRAPH** | Co-presence relationship graph (5-min buckets) and Signal Lab full-history RSSI inspector |
| **09 ACT** | Deck controls, scene presets (`PATROL`, `HUNT`, `SLEEP`), and Command Receipts audit log |

The operator codename is configurable and hot-swappable from the Operator Dock; the default is
`RECON01`.

---

## Rebuild from scratch

This is the path a new operator should follow. Each step maps to a file or doc in this repo.

### 1 — Flash the base

```
LineageOS 18.1 (Android 11) for TB-X704   +   Magisk 27.0 rooted boot image
```

> **Root gotcha.** If the on-device TWRP installer freezes during a Magisk flash — a known failure
> mode on this hardware — skip the phone entirely. Patch the stock `boot.img` offline with
> `magiskboot` on any x86_64 Linux box and `fastboot flash boot` the result. Full procedure in
> [`docs/reconstruction.md`](docs/reconstruction.md#root-offline-boot-patch).
>
> **Boot recovery runbooks.** Before wiping `/data` or reflashing partitions, check the post-Dec-18
> recovery procedures in `docs/reconstruction.md`:
> - [GPU firmware recovery (`a506_zap` logo hang)](docs/reconstruction.md#gpu-firmware-recovery-a506_zap-logo-hang) — fix modem-reflash GPU firmware mismatches in `/firmware/image`
> - [Recovery bootloop (`misc` and BCB)](docs/reconstruction.md#recovery-bootloop-misc-and-bcb) — inspect, back up, and clear stale `boot-recovery` flags
> - [ADB key survival (`adb_keys`)](docs/reconstruction.md#adb-key-survival-adb_keys) — back up and restore `/data/misc/adb/adb_keys` across `/data` wipes
> - [Boot-log and `pstore` triage](docs/reconstruction.md#boot-log-and-pstore-triage) — pull `console-ramoops`, `last_kmsg`, `dmesg`, `logcat`, and host boot logs

### 2 — Build the chroot

Provision an Ubuntu 22.04 arm64 rootfs at `/data/local/linux` with `python3`, `openssh-server`,
`nginx-light`, and `openssl` installed offline (no ACME or external certificate fetches). Three
directories plus the TLS proxy binary and its shared libraries are required beyond a stock rootfs
and are the classic restore failure point:

```
usr/sbin/nginx               # nginx-light TLS 1.2+ reverse proxy binary
usr/lib/aarch64-linux-gnu    # libc, dynamic loader, libssl/libcrypto/libpcre*
usr/lib/python3.10           # stdlib, including _sqlite3
etc/                         # real directory: passwd, group, ssh host keys
```

A backup that skips any of these produces a chroot where every dynamic binary fails silently.

Generate the offline self-signed LAN certificate and private key inside the chroot (root-owned,
`deck.key` mode `0600`, `deck.crt` and `nginx-deck.conf` mode `0644`):

```sh
# inside the chroot (replace <tablet-ip> with the device's LAN IP)
/root/deck/tls/gen_self_signed_cert.sh <tablet-ip>
# writes /root/deck/tls/deck.crt (0644) and /root/deck/tls/deck.key (0600)
# proxy config lives at /root/deck/tls/nginx-deck.conf (0644)
```

### 3 — Deploy

```
deck/                    ->  /root/deck
                             (inside the chroot)
boot/10-a506-zap-pil.sh  ->  /data/adb/post-fs-data.d/10-a506-zap-pil.sh
                             (chmod 755)
boot/99-deck.sh          ->  /data/adb/service.d/99-deck.sh
                             (chmod 755)
boot/bcb_hygiene.sh      ->  /data/adb/bcb_hygiene.sh
                             (chown 0:0, chmod 700)
boot/stage2-service.sh   ->  stage2 module service.sh
```

Stage your verified msm-variant Adreno 506 GPU firmware (`a506_zap.mdt`, `a506_zap.b00`,
`a506_zap.b01`, `a506_zap.b02`) and its SHA-256 manifest (formatted per
`boot/a506_zap.sha256.template`) under `/data/adb/a506_zap/` (`chown -R 0:0`, dir `0700`, files
`0644`). Proprietary firmware blobs are never committed to git.

> **Modem reflash trap.** Reflashing the `modem` partition on TB-X704V overwrites
> `/firmware/image/a506_zap.*` and hangs the tablet at the boot logo if the GPU firmware mismatches
> the kernel PIL loader. Use `sh boot/flash-modem.sh --manifest <a506_zap.sha256> <modem.img>` when
> flashing modem images; `10-a506-zap-pil.sh` automatically restores the verified staged copy on the
> next boot. Full procedure in
> [`docs/reconstruction.md`](docs/reconstruction.md#modem-partition-reflash-trap-a506_zap-gpu-firmware--pil).

> **Surviving `/data` wipes.** Everything above lives on `/data` and vanishes on a wipe, along with
> `/data/misc/adb/adb_keys`. To keep unattended USB ADB working on the first boot after a wipe,
> bundle your local `~/.android/adbkey.pub` into the boot image `overlay.d` ramdisk with
> `boot/patch-boot-adb-keys.sh` before `fastboot flash boot` (see
> [`docs/reconstruction.md`](docs/reconstruction.md#root-offline-boot-patch)).
> During `post-fs-data`, `boot/restore-adb-keys.sh` atomically restores `/data/misc/adb/adb_keys`
> (`0640`, `system:shell`, `u:object_r:adb_keys_file:s0`) before `adbd` starts.

### 4 — Reboot. Walk away.

The early-boot `post-fs-data.d` hook verifies `/firmware/image` and `/vendor/firmware` before KGSL
init (restoring `a506_zap` idempotently only if missing or mismatched), and the `service.d` boot
hook prepares every chroot mount, logs PIL guard status, and relaunches every daemon with no manual
steps.

### Verify

```sh
# from any machine on the LAN (HTTPS via chroot nginx-light on :8443)
curl --cacert deck.crt -H "Authorization: Bearer <token>" \
  https://<tablet-ip>:8443/api/stage2

# or with -k before copying /root/deck/tls/deck.crt to the workstation
curl -k -H "Authorization: Bearer <token>" \
  https://<tablet-ip>:8443/api/stage2

# on-device kiosk loopback check (inside the chroot)
curl -H "Authorization: Bearer <token>" http://127.0.0.1:8400/api/stage2

# shell access into the deck
ssh -p 2222 root@<tablet-ip>
```

### Day-to-day

```sh
# safe daemon restart cycle (root, Android shell)
chroot /data/local/linux /usr/bin/python3 /root/deck/deck_cycle.py \
  /root/deck/deck_server.py

# watch what is happening (Android host)
tail -f /data/local/linux/root/deck/logs/deck.log

# watch what is happening (inside the chroot)
tail -f /root/deck/logs/deck.log

# inspect harvested kernel panic / ramoops captures (inside the chroot)
ls -la /root/deck/logs/pstore/
```

---

## Repository layout

```
.
├── README.md
├── RELEASES.md
├── docs/
│   └── reconstruction.md             # rebuild-from-dead-device notes + traps
├── boot/                             # deployed under /data/adb (Android side)
│   ├── 10-a506-zap-pil.sh            # post-fs-data.d: a506_zap verify/restore
│   ├── a506_zap.sha256.template      # SHA-256 manifest template (no blobs)
│   ├── bcb_hygiene.sh                # one-shot BCB inspection + clear
│   ├── flash-modem.sh                # host fastboot modem wrapper + verifier
│   ├── 99-deck.sh                    # service.d hook: mounts + PIL + watchdog
│   ├── stage2-service.sh             # stage2 module: waits for deck + capture
│   ├── restore-adb-keys.sh           # overlay.d post-fs-data: restores keys
│   ├── patch-boot-adb-keys.sh        # host magiskboot helper for adbkey.pub
│   └── overlay.d/
│       └── init.deck_adb.rc          # Magisk overlay.d init trigger
├── deck/                             # deployed to /root/deck (inside chroot)
│   ├── VERSION
│   ├── deck_server.py                # telemetry server + API (:8400)
│   ├── tls/                          # nginx TLS proxy (:8443) + cert helper
│   ├── index.html                    # 9-tab deck UI (offline, Chrome 56 ES5)
│   ├── map_es56.html · amap_es56.js  # Chrome 56 kiosk map shell + projection
│   ├── rf_collector.py               # sensor fusion -> rf.db
│   ├── rf_watchdog.py                # alert engine
│   ├── sensor_daemon.py              # evdev motion/light -> sensors.jsonl
│   ├── scout_ingest.py               # wireless ADB Scout cellular/GNSS ingest
│   ├── rndis_keep.py · rndis_keep.sh # USB RNDIS link + IPv4 keepalive
│   ├── lte/
│   │   ├── lte_watch.py              # diag supervisor
│   │   └── qcsuper/                  # vendored capture tool (ADB stripped)
│   ├── lte_decode.py · modem_log.py · gnss_log.py
│   ├── talk_ptt.py · usb_pull.py
│   ├── deck_supervisor.py · deck_cycle.py · deck_watchdog.sh
│   ├── rfdb.py · rfdb_fleet.py       # rf.db schema + multi-node provenance
│   ├── state_io.py · trusted_io.py   # atomic state/JSONL + root trust I/O
│   ├── terminal_layout.py · census.py · soak_sample.py · db_inspect.py
│   ├── atdrv*.py · direct2.py · diag_check.py · ld_test.py · lte_dm.py
│   ├── lte_restart.py · launch_keep.sh · launch_loggers.sh · rs.sh
│   ├── lab/                          # isolated, opt-in R&D labs (gated)
│   │   ├── rfmap/ · rf_room_map.py   # RF mapping + Wi-Fi motion/PHY labs
│   │   ├── kernel_tier1/             # Tier-1 kernel swap + DTB verifier
│   │   ├── mainline_probe/           # lk2nd RAM-boot + TB-X704V DTS gate
│   │   ├── power_profile/            # battery guard + thermal profiles
│   │   ├── net_mesh_probe/           # WireGuard, TUN + HTB QoS mesh lab
│   │   ├── vault_sentinel/           # moonshot: tracepoints + signed vault
│   │   ├── chronometer/              # moonshot: offline LAN NTPv4 probe
│   │   ├── optical_probe/            # moonshot: optical witness + bridge
│   │   ├── sensor_probe/             # moonshot: 9-DOF + barometer probe
│   │   ├── ultrasonic_modem/         # moonshot: HF ultrasonic FSK modem
│   │   ├── rtl_sdr/ · gnss_probe/    # moonshot: libusb RTL-SDR + dual GNSS
│   │   ├── modem_ctrl_probe/         # moonshot: SMD AT + QMI probe
│   │   ├── standalone_diag_probe.py · lte_phy_tap.py · acoustic_probe.py
│   │   ├── wifi_motion_lab.py · wifi_monitor_probe.py · wifi_phy_probe.py
│   │   └── runtime.py · gates.py · prima_con_mode.py · wifi_sockets.py
│   ├── assets/                       # operator portraits, splash video
│   ├── fonts/                        # JetBrains Mono woff2 (offline)
│   ├── STAGE2_REPORT.md              # measured phase-status report
│   └── STAGE2_5_REPORT.md
├── scripts/
│   └── bench_map_projection.py       # map projection + ETag 304 benchmark
└── tests/                            # Python & shell regression test suites
```

Runtime data — `rf.db`, capture rings, logs, tokens — is gitignored and regenerates on device.

---

## LTE capture, SIM-less

The node runs fully capable with **no SIM**. The capture pipeline, decode chain, and ring buffers all
operate without one, and every consumer reports `STANDBY_NO_SIM` rather than inventing state. When a
SIM is present and the modem camps a cell, SIB1 facts (MCC / MNC / TAC / cell IDs) flow into `rf.db`
automatically and the armed alert rules activate. No reconfiguration required.

---

## Attribution

- [qcsuper](https://github.com/P1sec/QCSuper) — LTE DIAG capture tool, vendored under `deck/lte/qcsuper/` with unused cross-platform host ADB binaries stripped (see its own LICENSE / README)
- [LineageOS 18.1](https://lineageos.org) — base ROM
- [Magisk 27.0](https://github.com/topjohnwu/Magisk/releases/tag/v27.0) — root
- [Ubuntu 22.04 arm64 base](http://cdimage.ubuntu.com/ubuntu-base/releases/22.04/release/) — chroot rootfs
- [JetBrains Mono](https://www.jetbrains.com/mono/) — UI typeface, served locally

## License

Code in this repository: **MIT**. Vendored components retain their own licenses.
