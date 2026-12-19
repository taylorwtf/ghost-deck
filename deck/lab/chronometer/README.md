# Ghost Deck Lab Spike: Isolated Offline Chronometer & LAN NTPv4 Probe

## Purpose

`deck/deck_supervisor.py:L128-L141` polls hardcoded public NIST `129.6.1.1:123` every
1800 seconds, violating OFFLINE-FIRST operation and silently failing on standard 48-byte
NTP responses (`d[40:84]` unpacks 44 bytes with `!11I`).

`deck/lab/chronometer/` is an isolated, opt-in R&D lab package (pure Python 3 standard
library) that:
1. Probes kernel and chroot timekeeping capabilities non-destructively (`adjtimex(2)`,
   `clock_adjtime(2)`, `CAP_SYS_TIME`, `CAP_NET_BIND_SERVICE`, and `/dev/rtc0`).
2. Fuses checksum-verified GNSS UTC (`deck/lab/gnss_probe/nmea_capture.py` `parse_rmc()`
   / `parse_ubx_nav_pvt()`, `out/status.json`, `out/gnss_lab.jsonl`), secondary modem
   `qc_offset` (`/data/adb/edge-core/decode_state.json`), and `/dev/rtc0` holdover drift.
3. Disciplines system time only when explicitly enabled (`DECK_LAB_CHRONOMETER_APPLY=1`)
   and permitted by kernel capabilities, preferring smooth slewing and falling back to
   read-only telemetry on `EPERM`.
4. Serves an opt-in local LAN NTPv4 responder (RFC 5905 48-byte packets) bound strictly
   to loopback or explicit local LAN interfaces with zero outbound WAN traffic.

Production daemons (`deck/deck_supervisor.py`, `deck/rf_collector.py`, `deck/amap_es56.js`,
`deck/index.html`) are **not modified** by this spike.

## Safety & Opt-In Guards

- **Opt-in required**: Must set `DECK_LAB_CHRONOMETER=1`; otherwise writes
  `STANDBY_OPT_IN_DISABLED` to `out/status.json` and exits cleanly.
- **Exclusive lockfile**: Acquires a non-blocking `flock` (`O_NOFOLLOW`) on
  `deck/lab/chronometer/out/chronometer.lock`; exits cleanly with
  `STANDBY_LOCK_CONTENTION` on contention.
- **Read-only by default**: Clock adjustment requires `DECK_LAB_CHRONOMETER_APPLY=1`
  **and** verified `CAP_SYS_TIME` + `adjtimex(2)`/`clock_adjtime(2)`. On `EPERM`,
  latches read-only mode immediately without retrying blocked syscalls.
- **ZERO-MOCK**: Reports `STANDBY` and NTP `LI=3`, `stratum=16`, `ref_id=INIT` when
  neither GNSS UTC nor fresh modem `qc_offset` is active.
- **OFFLINE-FIRST**: Zero outbound WAN traffic, zero DNS lookups; LAN NTP rejects
  `0.0.0.0`, `::`, and public routable IPs.
- **Bounded telemetry**: `out/chronometer_lab.jsonl` is copy-truncated at 2 MiB
  (2 backups) and `out/status.json` is written atomically via PID-scoped temp + `os.replace`.

## Unverified Hardware Assumptions

As documented in `deck/STAGE2_5_REPORT.md:L41-L42`, Android seccomp blocks `reboot(2)`
with `EPERM` inside the Ubuntu 22.04 chroot on TB-X704V (`3.18.140-lineageos`). The
following remain **unverified** until probed on the live tablet:

1. Whether `adjtimex(2)`, `clock_adjtime(2)`, and `CAP_SYS_TIME` are permitted inside
   the chroot or return `EPERM` under Android seccomp.
2. Whether `CAP_NET_BIND_SERVICE` is available to bind privileged UDP port `123`
   (defaulting to unprivileged UDP port `1123`).
3. Whether `/dev/rtc0` read (`RTC_RD_TIME`) and write access succeed inside the chroot.

## On-Device Verification Plan (TB-X704V)

```sh
# 1. Disconnect WAN and run a single capability + source probe pass
DECK_LAB_CHRONOMETER=1 python3 /root/deck/lab/chronometer/probe.py --once --json

# 2. Run continuously with opt-in local LAN NTPv4 on unprivileged UDP 1123
DECK_LAB_CHRONOMETER=1 \
DECK_LAB_CHRONOMETER_NTP_BIND=127.0.0.1 \
DECK_LAB_CHRONOMETER_NTP_PORT=1123 \
python3 /root/deck/lab/chronometer/probe.py --interval 2.0

# 3. Inspect atomic status and capability probe outputs
cat /root/deck/lab/chronometer/out/capabilities.json
cat /root/deck/lab/chronometer/out/status.json
```

## Graduation Criteria

Do **not** promote into production (`deck/deck_supervisor.py`, `deck/rf_collector.py`,
`deck/index.html`) until all of the following pass on-device:

1. Continuous 24-hour offline soak on TB-X704V with zero interference to
   `deck_watchdog.sh`, `/dev/diag`, or `:8400` and chronometer RSS under 30 MB.
2. Verified on-device clock-discipline path (kernel slew via `adjtimex(2)`/`clock_adjtime(2)`
   or documented Android-side helper if seccomp blocks `CAP_SYS_TIME`) holds offset
   within 500 ms under GNSS lock or tracks `qc_offset` cleanly indoors.
3. LAN NTP responder serves 1000+ consecutive local queries with zero malformed packets
   and clean `STANDBY` (`LI=3`, stratum `16`) transitions on source loss.
