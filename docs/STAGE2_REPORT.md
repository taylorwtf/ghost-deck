# STAGE 2 — TB-X704V RF Telemetry & Watchdog Deck (status 2026-11-27)

Device: TB-X704V sn 29c95dba, A7.1.1, MSM8953, Magisk 27, chroot Ubuntu 22.04.5 arm64 (/data/local/linux).
Zero-mock policy: every value below is measured or explicitly STANDBY.

## Phase status

| Phase | State | Evidence |
|---|---|---|
| 1 AUDIT | DONE | `rf_capabilities.json` (device + merged dual-audit), raw dumps `raw_audit{,2,3,4,5}.txt` |
| 2 LTE/DIAG | DONE (STANDBY_NO_SIM) | `lte_watch.py` holds sole /dev/diag across cold reboot; QCSuper rotates pcap/DLF into ring, 250 MB cap enforced; 30,783 DIAG bytes from live modem; hq_ftm factory daemon masked via module overlay (verified `/proc/exe=/system/bin/sh`); `bitstring 4.3.0` (<5) per spec |
| 3 COLLECTOR | LIVE, partial sources | `rf_collector.py`: SQLite WAL `/root/deck/rf.db`, wpa_supplicant ctrl socket (pure-Python client), USB hot-plug poll, publishes `deck_state.json`. Wi-Fi LIVE (0 neighbors visible in current RF environment); RTL-SDR STANDBY_NOT_PRESENT; BLE STANDBY_STACK_LOCKED; GNSS STANDBY_NO_CLIENT_PATH |
| 4 WATCHDOG | LIVE | `rf_watchdog.py`: NEW_BSSID/EVIL_TWIN/OPEN_CIPHER active; LTE rules armed for SIM; `/api/stage2` verified serving state+alerts over deck HTTP |
| 5 UI | DONE (audited) | 4-tab brutalist deck (1920x1200, no scroll, WS+Canvas, JetBrains Mono woff2 served offline from `/fonts/`): TACTICAL / LTE-DIAG / WIFI-BLE / FORENSICS with CSV+GeoJSON exports, ring download links, one-click BASELINE (`/api/action` → `wd_reset` → watchdog rebase). Screenshot audit via adb screencap: all 4 tabs render clean (fonts, no overlap/clipping); ring list capped 12 after first-pass clip. WebSocket LINK WS live, poll fallback armed. Post-fix re-capture pending (adb bridge i9 down) |
| 6 VERIFY | DONE | Cold reboot #2 (post-UI): deck, lte_watch, qcsuper, collector, watchdog, kiosk all auto-start (uptime 2 min check). 23-sample/22-min soak: peak pipeline RSS 111 MB (<350 target; core 4 procs ~50 MB, qcsuper window 55-61 MB cycling), MemAvailable steady 2.3 G, zero RSS growth, 0 OOM (dmesg grep 0, last_kmsg clean). Boot bug found+fixed: wifi supplicant-socket bind mount lost on reboot → service.sh now `mount -o bind` before collector launch |

## Honest gaps / blockers
- SIM ABSENT: LTE decode stays STANDBY (no serving cell); DIAG + ring + rules re-arm automatically when `rf_state.json` sidecar reports `sim=READY`.
- DIAG uplink (2026-11-27 late): writes to `/dev/diag` return EIO/EINVAL — QC diagchar muxes request traffic to the USB diag port. UNLOCKED via `setprop sys.usb.config diag,adb`: tablet enumerates VID_05C6:901D, MI_00 bound to official Qualcomm QUD driver (github qualcomm/qcom-usb-kernel-drivers v1.00.95.6, sha cross-verified, `pnputil /add-driver qcwdfser.inf /install`) = **COM3 "Qualcomm HS-USB Android DIAG 901D"** on i9. QCSuper `--usb COM3 --info` handshakes: MSM8953, MPSS.TA.2.3.c1-00263-8953_GEN_PACK-1.114372.1.115582.1. Capture loop: i9 `C:\diag\cap_sync.ps1` (qcsuper 10-min windows, 250 MB cap, serves `C:\diag\ring` on 127.0.0.1:8099) + `adb reverse tcp:8099` + tablet `/root/deck/usb_pull.py` -> `/root/deck/lte/usb_ring` (deck shows `usb__*` files, downloadable). i9 persistence: scheduled task `TBX_DIAG_CAPTURE` (onlogon) + WMI spawn for current session; Windows sshd kills non-detached children, Task Scheduler /run flaky on live sessions. NOTE: payloads 0-byte until modem camps a cell — SIM absent and no serving cell observed; pipeline itself proven live (DMS handshake OK). Reboot reverts `sys.usb.config` (persist left at mtp,adb on purpose); `adb reverse` needs i9 re-arm (cap_sync reapplies every 10 min).
- rfprobe dex (Android-side cell/BLE/GNSS feeder, com.local.rfprobe.Main, serves /v1/*): crashes as app_process root — binder denied from magisk su domain. Next attempt: run in shell domain; fallback = Settings-UI BT enable + rewritten dex.
- BLE: A7 Lenovo `svc` has no bluetooth subcommand; binder enable returns "not connected". Enable-via-UI (input tap) or hci takeover are the two candidate unlocks.
- GNSS: no chroot device path; planned feed = kiosk WebView geolocation → POST into deck (pairs with Phase 5).
- RTL-SDR: stock kernel exposes no dvb/rtl .ko and no /proc/config.gz; hot-plug poll detects enumeration, but decoding is UNAVAILABLE without kernel support.
- Wi-Fi 5 GHz: not yet *proven* (zero scan neighbors). Proof path: move to RF with neighbors, `wifi_5ghz_seen` flips from data, not claims.

## Persistence map
- Magisk module `tb-x704v-stage2`: masks hq_ftm; service.sh starts lte_watch, rf_collector, rf_watchdog after deck gate (:8400 listening).
- Stage 1 module `tb-x704v-edge` untouched (zRAM 1 GB, Battery Guard, kiosk-watch, sshd :2222 all survived; ssh key for Mac authorized this session).
- Rollback: `rm -rf /data/adb/modules/tb-x704v-stage2` + reboot.

## Ops notes (hard-won)
- Windows adb bridge: run device logic via pushed .sh (cmd.exe eats &&/quotes); Android toybox lacks awk and head -c — parse on chroot side.
- Inside sshd session you are ALREADY in chroot — never re-wrap `chroot /data/local/linux` from there.
- `pkill -f <name>` from ssh self-matches the command line — use `setsid nohup python3 ... & disown` to launch, bracket patterns only, or explicit PIDs.
- Deck restart needs no manual nudge afterwards: kiosk-watch reloads WebView (UA logged).
- Deck UI endpoints: `/ws` (hand-rolled RFC6455, 2 s bundle push), `/api/wifi`, `/api/ring`, `/ring/<file>`, `/api/export/{wifi,cells,events,gnss}` CSV, `/api/export/geojson` (GNSS-fix-gated, empty until real fix), `/fonts/*.woff2`, `POST /api/action {action:"baseline"}`.
- Soak sampler: `/root/deck/soak_sample.py` → `/data/adb/edge-core/soak.log` (per-proc VmRSS + MemAvailable per minute).

## LTE broadcast decode (SIM-less), 2026-11-28 02:xx UTC
- DLF framing cracked empirically: QCSuper DLF = 12B log headers (len, log_code, QC epoch time);
  QCSuper pcap = GSMTAP over UDP/4729 inside pcap records. Log code 0xB0C0 = LTE RRC OTA
  (ext header: phy_cellid u16 @+4, freq, sfn, channel_type; baseband channel constants 0x2d-0x31).
- `lte_decode.py` (tablet, chroot): incremental DLF tail-parsing over usb_ring, pycrate install
  via backhaul (i9 http 8099, wheel + sys.py shim), persistent cell cache
  `/data/adb/edge-core/decoded_cells.json`, upserts to rf.db `cells`, merges `cells` +
  `state=DIAG_SIB_LIVE` + `diag_decode_ts` into lte_state.json. Boot-launched by service.sh.
- Live result (no SIM): 59k diag logs/window parsed; 234 GSMTAP frames all LTE RRC; decoded cells
  PCI 208 and PCI 367 @ EARFCN 2000 (Band 7) — real broadcast telemetry, cached across reboots.
- Watchdog: NEW_CELL rule (pci:tac tuples, SIM-agnostic) consumes lte_state cells;
  rules_active flips to LTE:CELLWATCH_ACTIVE when feed present. Baseline reset clears cell set.
- Collector: publishes `lte=DIAG_SIB_LIVE` + `lte_cells[]` into deck_state while decode fresh (<900s).
- lte_watch: write_state merges decode fields when fresh (stop-clobber).
- Root cause of clobber race: service.sh launched `/root/deck/lte/lte_watch.py` (stale copy);
  patched canonical `/root/deck/lte_watch.py` swapped onto that path; all future edits land deck-root.
- Deployment path with WiFi-L2 down: `adb push` + `su cp` into deck dir, `selfpull` action
  (deck fetches its own files from i9 ring over adb-reverse :8099), `readf` action for state
  introspection, `decode` action for one-shot. Mac<->tablet WiFi L2 currently broken (router
  rework); USB is the authoritative control plane.

## Final UI audit (screencaps via adb, 2026-11-28 02:2x UTC)
- TACTICAL: ALERTS 2 + WATCHDOG FEED shows both NEW_CELL lines live; stat cards DIAG BYTES 120253, CELL SAMPLES 14. Clean.
- LTE/DIAG: status big-text `DIAG_LIVE_VIA_USB`; CELL table renders PCI 367/208, EARFCN 2000, BAND B7 (TAC/RSRP/… dashes until SIB1/meas decode); ring list 12 rows, no clipping. Clean.
- WIFI/BLE: `no BSS seen (LIVE, environment quiet)` (honest empty RF env), BLE/RTL-SDR STANDBY panels verbatim. Clean.
- FORENSICS: 5 export buttons + ARCHIVE list of usb_cap ring files with sizes. Clean.
- Tab strip needs taps at y=40, x-centers 690/890/1090/1290 (layout is 1:1 physical px).

## SIM-conditional fields (honest state)
RSRP/RSRQ/SINR/TA and TAC/eNodeB populate only when the modem camps authenticated (SIM insert
auto-re-arms: lte_watch sidecar + decode merge + watchdog already consume whatever appears).
Zero-mock contract kept: those columns render as dashes, never placeholders.

## Soak note
Earlier 20-min soak: pipeline peak 111 MB RSS, 0 OOMs, auto-start on cold reboot.
Post-decode addition (lte_decode ~15-25 MB steady) keeps total well under the 350 MB gate.
