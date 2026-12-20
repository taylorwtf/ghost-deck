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
│  ANDROID HOST                                                     │
│  LineageOS 18.1 (Android 11)  +  Magisk 27.0 root                │
│                                                                   │
│   /data/adb/service.d/99-deck.sh      <- boot hook               │
│     1. prepare chroot mounts   (proc · /dev · devpts · sockets)  │
│     2. supervise watchdog       (relaunch if dead, every 20 s)    │
├──────────────────────────────────────────────────────────────────┤
│  CHROOT   /data/local/linux      Ubuntu 22.04 arm64              │
│                                                                   │
│   deck_watchdog.sh  ──>  python3 daemons from /root/deck         │
│                                                                   │
│     deck_server      :8400   deck UI + telemetry API             │
│     qcsuper          :9999   LTE DIAG capture (pcap / dlf)       │
│     sshd             :2222   key-auth shell                      │
│     rf_collector / rf_watchdog / lte_decode / gnss / modem ...   │
└──────────────────────────────────────────────────────────────────┘
```

The Android side owns **boot and recovery**. The chroot owns **sensing**. They never cross-depend at
runtime — the chroot can be wiped and rebuilt while Android stays intact, and vice versa.

---

## The stack

Every daemon below runs inside the chroot and is supervised. Use `deck_cycle.py` to restart things —
never bare `kill` / `pgrep`.

| Daemon | Role |
|---|---|
| `deck_server.py` | Telemetry web server. Serves the deck UI on `:8400` and the `/api/stage2` state feed; CSV + GeoJSON export; one-click baseline reset. |
| `rf_collector.py` | Fusion collector. Wifi / BLE / GNSS scans and LTE state land in a SQLite WAL database (`rf.db`). Absent sensors report `STANDBY`. |
| `rf_watchdog.py` | Alert engine. `NEW_BSSID` / `EVIL_TWIN` / `OPEN_CIPHER` detection armed on the live feeds. |
| `lte_watch.py` | LTE supervisor. Holds sole ownership of `/dev/diag`, launches qcsuper, enforces the ring-buffer cap. |
| `qcsuper` | Vendored upstream tool. Captures DIAG traffic into rolling pcap + DLF ring files. |
| `lte_decode.py` | Decodes DLF captures into SIB1 cell facts (MCC / MNC / TAC / cells) and writes them to `rf.db`. |
| `modem_log.py` | Deep modem telemetry logger. |
| `gnss_log.py` | Continuous GNSS position logger. |
| `talk_ptt.py` | Push-to-talk. |
| `usb_pull.py` | Pulls ring captures off a tethered host into the deck. |
| `deck_supervisor.py` / `deck_cycle.py` | Lifecycle management and tiered battery load shedding (`<15%` sleeps screen & force-stops `com.local.deckkiosk`; `<8%` stops `lte_decode.py`, `modem_log.py`, `gnss_log.py`, `talk_ptt.py`; `>=22%` restores both). Shed state lives strictly in memory so reboots re-evaluate live battery capacity from `/sys/class/power_supply/battery/capacity` (bind-mounted by `boot/99-deck.sh`, configurable via `DECK_BATTERY_CAPACITY_PATH`). |
| `deck_watchdog.sh` | Emergency shell fallback supervisor — relaunches missing daemons and kiosk every 20 s. Note: tiered battery load shedding requires `deck_supervisor.py`. |

---

## The deck UI

A single-file offline web app served over HTTPS on the LAN at `https://<tablet>:8400/` (and over
loopback HTTP at `http://127.0.0.1:8400/` for the on-device Chrome 56 kiosk WebView). Four tabs,
brutalist dark theme, JetBrains Mono served from local files — it renders identically with the WAN
down.

| Tab | Contents |
|---|---|
| **TACTICAL** | Live sensor state, operator link, alert feed |
| **LTE-DIAG** | Capture rings, decoded cell facts, pipeline status |
| **WIFI-BLE** | Scan results, BSSID history, evil-twin detection |
| **FORENSICS** | Database browse, export, baseline reset |

The operator codename is configurable; the default is `RECON01`.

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

Provision an Ubuntu 22.04 arm64 rootfs at `/data/local/linux`. Three directories are required beyond
a stock rootfs and are the classic restore failure point:

```
usr/lib/aarch64-linux-gnu    # libc + dynamic loader
usr/lib/python3.10           # stdlib, including _sqlite3
etc/                         # real directory: passwd, group, ssh host keys
```

A backup that skips any of these produces a chroot where every dynamic binary fails silently.

### 3 — Deploy

```
deck/                        ->  /root/deck                                     (inside the chroot)
boot/10-a506-zap-pil.sh      ->  /data/adb/post-fs-data.d/10-a506-zap-pil.sh   (chmod 755)
boot/99-deck.sh              ->  /data/adb/service.d/99-deck.sh                 (chmod 755)
boot/bcb_hygiene.sh          ->  /data/adb/bcb_hygiene.sh                       (chown 0:0, chmod 700)
boot/stage2-service.sh       ->  stage2 module service.sh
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
> (`0640`, `root:shell`, `u:object_r:adb_keys_file:s0`) before `adbd` starts.

### 4 — Reboot. Walk away.

The early-boot `post-fs-data.d` hook verifies `/firmware/image` and `/vendor/firmware` before KGSL
init (restoring `a506_zap` idempotently only if missing or mismatched), and the `service.d` boot
hook prepares every chroot mount, logs PIL guard status, and relaunches every daemon with no manual
steps.

### LAN TLS setup (offline)

By default `deck_server.py` binds to loopback (`127.0.0.1:8400`) over HTTP so the on-device Android
kiosk WebView (`com.local.deckkiosk`) connects automatically without certificate prompts.

When binding to a LAN interface (`DECK_BIND_HOST=0.0.0.0` or the tablet's LAN IP), `deck_server.py`
**fails closed** unless native TLS is configured via `DECK_TLS_CERT` and `DECK_TLS_KEY`. Provision a
self-signed certificate and `0600` private key completely offline inside the chroot:

```sh
# inside the chroot: generate an offline cert with SANs for the tablet IP & hostname
sh /root/deck/gen_tls_cert.sh --ip <tablet-ip> --host <tablet-hostname> \
  --cert /root/deck/tls/deck.crt --key /root/deck/tls/deck.key

# export TLS paths when running deck_server.py on a LAN bind
export DECK_BIND_HOST=0.0.0.0
export DECK_TLS_CERT=/root/deck/tls/deck.crt
export DECK_TLS_KEY=/root/deck/tls/deck.key
```

When TLS is enabled, `deck_server.py` negotiates TLS 1.2+, marks `deck_token` cookies `Secure` and
`SameSite=Strict`, emits `Strict-Transport-Security`, and streams telemetry over `wss://`. HTML
responses also enforce a per-request nonce `Content-Security-Policy`. For temporary local debugging
without TLS on a non-loopback bind, set `DECK_ALLOW_INSECURE_HTTP=1` explicitly.

### Verify

```sh
# from any machine on the LAN (trust /root/deck/tls/deck.crt with --cacert)
curl --cacert deck.crt -H "Authorization: Bearer $(cat deck_token)" https://<tablet-ip>:8400/api/stage2

# shell access into the deck
ssh -p 2222 root@<tablet-ip>
```

### Day-to-day

```sh
# safe daemon restart cycle (root, Android shell)
chroot /data/local/linux /usr/bin/python3 /root/deck/deck_cycle.py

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
├── docs/
│   └── reconstruction.md      # rebuild-from-dead-device notes + every device trap
├── boot/                      # deployed under /data/adb  (Android side)
│   ├── 10-a506-zap-pil.sh     #   post-fs-data.d hook: a506_zap PIL verify + restore
│   ├── a506_zap.sha256.template #  SHA-256 manifest format template (no blobs in git)
│   ├── bcb_hygiene.sh         #   one-shot BCB inspection + surgical clearing
│   ├── flash-modem.sh         #   host fastboot modem wrapper + adb stage verifier
│   ├── 99-deck.sh             #   service.d boot hook: mounts + PIL check + watchdog
│   ├── stage2-service.sh      #   stage2 module: waits for deck, starts capture
│   ├── restore-adb-keys.sh    #   overlay.d post-fs-data hook: restores adb_keys
│   ├── patch-boot-adb-keys.sh #   host magiskboot helper to bundle operator adbkey.pub
│   └── overlay.d/
│       └── init.deck_adb.rc   #   Magisk overlay.d init trigger for post-fs-data
└── deck/                      # deployed to /root/deck    (inside the chroot)
    ├── deck_server.py         #   telemetry server + API (native TLS + CSP)
    ├── gen_tls_cert.sh        #   offline self-signed TLS cert/key generator (SANs, 0600 key)
    ├── index.html             #   the deck UI (single file, offline assets)
    ├── map_es56.html · amap_es56.js
    ├── rf_collector.py        #   sensor fusion -> rf.db
    ├── rf_watchdog.py         #   alert engine
    ├── lte/
    │   ├── lte_watch.py       #   diag supervisor
    │   └── qcsuper/           #   vendored upstream capture tool (host ADB binaries stripped)
    ├── lte_decode.py · modem_log.py · gnss_log.py
    ├── talk_ptt.py · usb_pull.py
    ├── deck_supervisor.py · deck_cycle.py · deck_watchdog.sh
    ├── census.py · atdrv*.py · direct2.py · lte_dm.py · lte_restart.py
    ├── diag_check.py · db_inspect.py · rfdb.py · soak_sample.py
    ├── assets/                #   operator portraits, splash video
    ├── fonts/                 #   JetBrains Mono woff2 (offline)
    ├── STAGE2_REPORT.md       #   measured phase-status report
    └── STAGE2_5_REPORT.md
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
