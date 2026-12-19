# Isolated Power Profile Switcher & Versioned Battery Guard (`deck/lab/power_profile/`)

Isolated Python 3 standard-library R&D spike for tuning field battery endurance, thermal budgets, and 24/7 tethered kiosk battery protection on the Lenovo Tab 4 10 Plus (`TB-X704V`, MSM8953) without modifying production files (`deck/deck_server.py`, `boot/99-deck.sh`, `deck/deck_watchdog.sh`, `/dev/diag`, or `:8400`).

## Components

1. **Stage 1 — Read-Only Sysfs Capability Probe & Benchmark (`probe.py`)**:
   - Inspects `/sys/devices/system/cpu/cpu*/cpufreq/*`, `/sys/class/devfreq/*`, `/sys/class/power_supply/battery/*`, `/sys/class/power_supply/usb/*`, `/sys/class/thermal/thermal_zone*`, and `/sys/block/zram0/mm_stat` strictly read-only.
   - Marks PMIC controls (`charging_enabled`, `input_suspend`, `constant_charge_current_max`) and `devfreq` controls (`governor`, `available_governors`, `min_freq`, `max_freq`) as `unverified` until existence, mode bits, and write eligibility are verified on-device.
   - Includes a real-signal benchmark mode sampling `current_now * voltage_now / 1e9` mW and thermal zones using the exact scaling rules of `deck/deck_server.py:L309-L345` to offline JSONL logs.
2. **Stage 2 — Opt-In Profile Switcher (`profiles.py`)**:
   - Supports `recon_low_heat`, `balanced`, and `burst` profiles.
   - Snapshots all probed writable `cpufreq` and `devfreq` settings to `/data/local/lab/power_profile/baseline_snapshot.json` before any write.
   - Enforces a mandatory deadman timer (`--deadman-seconds > 0`) plus `SIGINT`, `SIGTERM`, `atexit`, and `finally` restoration so original governors and frequency limits restore automatically on exit, crash, signal, or timeout.
   - Logs real mW and thermal deltas to size-capped rotating offline JSONL (`/data/local/lab/power_profile/profile_session.jsonl`).
3. **Versioned Battery-Ceiling Guard (`battery_guard.py`)**:
   - Applies 40%–80% charge hysteresis using only PMIC attributes confirmed writable by Stage 1 (`charging_enabled`, `input_suspend`, or `constant_charge_current_max`).
   - Atomically updates `/data/local/lab/power_profile/guard.state` (configurable via `--guard-state-path` or `DECK_LAB_RUNTIME_ROOT`) in the whitespace-delimited format expected by `deck/deck_server.py:L343` (`<state_token> <capacity> <unix_ts>`), keeping lab state isolated from production `/data/adb/edge-core/guard.state` until graduation.
   - Enters `STANDBY` with a clear diagnostic if no writable PMIC attribute exists, and restores original PMIC charging control on `SIGINT`/`SIGTERM` or daemon exit.

## Guardrails

- **Opt-in required**: All entrypoints require `DECK_LAB_POWER_PROFILE=1`; otherwise they exit `0` with `STANDBY` (`STANDBY_OPT_IN_DISABLED`) and zero sysfs writes.
- **Chroot `/sys` detection**: Detects missing, empty, or unmounted `/sys` (since `boot/99-deck.sh:L482-L540` omits `/sys` in the Ubuntu chroot) and exits cleanly with `STANDBY` (`STANDBY_SYSFS_UNAVAILABLE`).
- **ZERO-MOCK**: Never synthesizes fake mW, thermal, `devfreq`, or PMIC readings.
- **OFFLINE-FIRST**: Python 3 standard library only; zero external network calls.
- **SELF-HEALING**: Catches all `OSError` and `PermissionError` failures, degrades cleanly to `STANDBY`, and always attempts baseline restoration on failure.
- **Single-writer & symlink safety**: Acquires a non-blocking `flock` lockfile under `/data/local/lab/power_profile/power_profile.lock` (`O_NOFOLLOW`, mode `0o600`) before mutating governors or PMIC nodes, refusing concurrent writers with `STANDBY` (`STANDBY_LOCK_CONTENTION`) and symlinked lock paths with `STANDBY` (`STANDBY_LOCK_UNSAFE_SYMLINK`).
- **Bounded lab storage**: All runtime artifacts default under `/data/local/lab/power_profile/` (overridable via `DECK_LAB_RUNTIME_ROOT`), and all JSONL logs rotate under a 10 MiB aggregate cap via `deck/lab/runtime.py`.

## Unverified Hardware Assumptions

Until Stage 1 runs on-device on the TB-X704V:
1. Writable PMIC charging attributes (`charging_enabled`, `input_suspend`, `constant_charge_current_max`) remain unverified.
2. Writable `devfreq` controls (`governor`, `available_governors`, `min_freq`, `max_freq`) remain unverified.
3. `/sys` mount visibility inside the Ubuntu chroot remains unverified (`boot/99-deck.sh:L482-L540` omits `/sys`).

## Usage (on-device)

```sh
# 1. Stage 1 read-only capability probe + 5-minute real-signal baseline benchmark
DECK_LAB_POWER_PROFILE=1 python3 /root/deck/lab/power_profile/probe.py \
  --manifest-out /data/local/lab/power_profile/capability_manifest.json \
  --benchmark-seconds 300 --interval 5

# 2. Stage 2 opt-in endurance profile with 10-minute deadman timer
DECK_LAB_POWER_PROFILE=1 python3 /root/deck/lab/power_profile/profiles.py \
  --profile recon_low_heat --deadman-seconds 600 --interval 5

# 3. Versioned 40%-80% tethered kiosk battery guard
DECK_LAB_POWER_PROFILE=1 python3 /root/deck/lab/power_profile/battery_guard.py \
  --low-pct 40 --high-pct 80 --interval 30
```

## Graduation Criteria

Do **not** modify `deck/deck_server.py:L1055-L1077` or `boot/99-deck.sh:L482-L562` until a 60-minute on-device soak test passes with:
1. Zero `deck_watchdog.sh` restarts.
2. Zero `:8400` telemetry drops and uninterrupted `/dev/diag` capture.
3. Verified real mW and thermal savings from Stage 1/Stage 2 JSONL logs.
