# Ghost Deck Lab Harness (`deck/lab/`)

Isolated R&D sandbox for probing live `TB-X704V` (`MSM8953`, Android `7.1.1`, Magisk `27.0`, Ubuntu `22.04` arm64 chroot) hardware and validating experimental sensor spikes without risking production daemons.

## Guardrails

- **ZERO-MOCK**: Every probe field and spike output must come from a real device read or explicitly report `STANDBY` / `UNAVAILABLE` with a reason string.
- **OFFLINE-FIRST**: Scripts under `deck/lab/` must use only Python 3 standard library modules available in the Ubuntu 22.04 chroot with zero external network calls.
- **PRODUCTION ISOLATION**:
  - Never add `deck/lab/` scripts to `FILES` in `deck/deck_watchdog.sh`.
  - Never open `/dev/diag` for writes (sole ownership belongs to `lte_watch.py`; stat-only checks are permitted).
  - Never bind `:8400` (owned by `deck_server.py`).
  - Write all experimental outputs, captures, and reports exclusively to `deck/lab/state/` — never write to `rf.db`, `deck_state.json`, or `/root/deck/logs/deck.log`.
- **MEMORY BUDGET**: Cap individual lab spikes below **50 MB RSS** (`lab_runner.py` defaults to `45 MB` and rejects ceilings above `50 MB`) so the combined device stack stays well under the **350 MB** soak limit recorded in `deck/STAGE2_REPORT.md`.

## Quick Start (Inside Chroot on `TB-X704V`)

### 1. Probe live hardware capabilities

```sh
python3 /root/deck/lab/hw_probe.py --out /root/deck/lab/state/hw_probe.json
```

`hw_probe.py` inspects:
- SoC identity (`MSM8953` via `/proc/cpuinfo`, `/sys/devices/soc0`, `/proc/device-tree`)
- Kernel version / ABI (`/proc/version`, `os.uname()`, `/proc/config.gz`)
- Android baseline (`7.1.1`, `TB-X704V` via `/system/build.prop` or read-only `getprop`)
- `/sys` mount health (rw status and the 13 production sysfs paths used by `deck_server.py` and `rf_collector.py`)
- `/dev/diag` presence via `os.lstat()` only (never opened)
- `/dev/bus/usb` and `/sys/bus/usb/devices` enumeration
- ALSA PCM devices (`/proc/asound/cards`, `/proc/asound/pcm`, `/dev/snd`)
- Input and IIO sensors (`/dev/input/event*`, `/sys/class/input/event*`, `/sys/bus/iio/devices`)
- GPU and DSP nodes (`/dev/kgsl-3d0`, `/dev/adsprpc-smd`) via `os.lstat()` only

### 2. Run an isolated spike with timeout and RSS caps

```sh
python3 /root/deck/lab/lab_runner.py /root/deck/lab/my_spike.py \
  --timeout 30 \
  --max-rss-mb 45
```

Artifacts are written strictly under `deck/lab/state/` (`<run_id>.report.json`, `<run_id>.stdout.log`, `<run_id>.stderr.log`).

## Real-Signal Verification Steps

Before considering any spike ready for production promotion, verify on the live `TB-X704V` tablet:

1. **Sysfs mount verification after cold reboot**:
   - Confirm `mount | grep "/data/local/linux/sys"` shows `/sys` mounted read-write inside the chroot.
   - Confirm `deck_server.py` returns live values for battery, thermal zones, zRAM, and CPU frequency.
2. **Live hardware probe**:
   - Run `python3 /root/deck/lab/hw_probe.py --out /root/deck/lab/state/hw_probe.json`.
   - Confirm `soc`, `kernel`, `android`, and `sysfs` report live kernel values and absent devices report `STANDBY` or `UNAVAILABLE` with explicit reasons.
3. **Real-signal capture**:
   - Execute the spike through `lab_runner.py` against real hardware stimuli and preserve the resulting capture log and JSON report under `deck/lab/state/`.
4. **Isolation check**:
   - Verify `deck_watchdog.sh`, `lte_watch.py` (`/dev/diag`), and `deck_server.py` (`:8400`) show zero restarts or errors in `/root/deck/logs/deck.log` during and after the spike run (including a deliberate timeout or failure test).
5. **Fault-injection / `STANDBY` fallback test**:
   - Disconnect or mask the target sensor/device and confirm the spike cleanly reports `STANDBY` or `UNAVAILABLE` without crashing or emitting synthetic values.

## Graduation Criteria (Promoting a Spike to Production)

A spike under `deck/lab/` may only be promoted into the production stack after passing **all four mandatory gates**:

### Gate 1 — 20-Minute Soak Under 350 MB Total RSS
- Run the candidate sensor pipeline alongside the full production stack (`deck_server.py`, `rf_collector.py`, `rf_watchdog.py`, `lte_watch.py`, `lte_decode.py`, `usb_pull.py`, `talk_ptt.py`) for at least **20 minutes**.
- Sample with `/root/deck/soak_sample.py` and verify:
  - Peak combined pipeline RSS stays strictly **< 350 MB**.
  - Zero OOM events (`dmesg` clean), steady `MemAvailable`, and zero monotonic RSS growth.
  - Survives a cold reboot with automatic recovery via `boot/99-deck.sh` and `deck/deck_watchdog.sh`.

### Gate 2 — Real-Signal Capture Log
- Attach a real-signal capture log from `deck/lab/state/` recorded on the live `TB-X704V` tablet proving authentic hardware readings with zero mocked fields.

### Gate 3 — `STANDBY` / `UNAVAILABLE` Fallback Test
- Include an automated offline unit test under `tests/` verifying that missing, unreadable, or driverless hardware yields `STANDBY` or `UNAVAILABLE` with an explicit reason string and zero exceptions.

### Gate 4 — Production Schema Integration Checklist
Complete every integration step when graduating the spike:

- **`deck/rf_collector.py`**:
  - Add the new sensor poll function with explicit `LIVE` / `STANDBY` / `UNAVAILABLE` state reporting.
  - Define or migrate SQLite WAL tables/columns in `rf.db` (idempotent `CREATE TABLE IF NOT EXISTS`).
  - Publish the new keys into `deck_state.json` with honest `STANDBY` defaults when absent.
- **`deck/amap_es56.js`**:
  - Bind any spatial/map telemetry fields using Chrome 56-compatible ES5/ES6 syntax (no external CDN or network fetches).
  - Render absent or uncalibrated fields as honest dashes or `STANDBY` indicators.
- **`deck/index.html`**:
  - Wire the telemetry fields into the 4-tab brutalist UI (`1920x1200`, no-scroll layout, offline JetBrains Mono fonts).
  - Support both WebSocket (`/ws`) push updates and HTTP poll fallback without clipping or overflow.
  - Only add a new standalone daemon to `FILES` in `deck/deck_watchdog.sh` if it cannot run inside `rf_collector.py`, and ensure `root:root 0700` trust compliance.
