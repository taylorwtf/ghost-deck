# Isolated Power Profile Switcher & Versioned Battery Guard (`deck/lab/power_profile/`)

Isolated Python 3 standard-library R&D spike for tuning field battery endurance, thermal budgets, and 24/7 tethered kiosk battery protection on the Lenovo Tab 4 10 Plus (`TB-X704V`, MSM8953) without modifying production files (`deck/deck_server.py`, `boot/99-deck.sh`, `deck/deck_watchdog.sh`, `/dev/diag`, or `:8400`).

## Components

1. **Stage 1 — Read-Only Sysfs Capability Probe & Benchmark (`probe.py`)**:
   - Inspects `/sys/devices/system/cpu/cpu*/cpufreq/*`, `/sys/class/devfreq/*`, `/sys/class/power_supply/battery/*`, `/sys/class/power_supply/usb/*`, `/sys/class/thermal/thermal_zone*`, and `/sys/block/zram0/mm_stat` strictly read-only.
   - Marks PMIC controls (`charging_enabled`, `input_suspend`, `constant_charge_current_max`) and `devfreq` controls (`governor`, `available_governors`, `min_freq`, `max_freq`) as `unverified` until existence, mode bits, and write eligibility are verified on-device.
   - Includes a real-signal benchmark mode sampling `current_now * voltage_now / 1e9` mW and thermal zones using the exact scaling rules of `deck/deck_server.py:L309-L345` to offline JSONL logs.
2. **Stage 2 — Opt-In Profile Switcher (`profiles.py`)**:
   - Supports `recon_low_heat`, `balanced`, and `burst` profiles.
   - Snapshots all probed writable `cpufreq` and `devfreq` settings to `out/baseline_snapshot.json` before any write.
   - Enforces a mandatory deadman timer (`--deadman-seconds > 0`) plus `SIGINT`, `SIGTERM`, `atexit`, and `finally` restoration so original governors and frequency limits restore automatically on exit, crash, signal, or timeout.
   - Logs real mW and thermal deltas to offline JSONL (`out/profile_session.jsonl`).
3. **Versioned Battery-Ceiling Guard (`battery_guard.py`)**:
   - Applies 40%–80% charge hysteresis using only PMIC attributes confirmed writable by Stage 1 (`charging_enabled`, `input_suspend`, or `constant_charge_current_max`).
   - Atomically updates `/var/log/sentinel/guard.state` in the whitespace-delimited format expected by `deck/deck_server.py:L343` (`<state_token> <capacity> <unix_ts>`).
   - Enters `STANDBY` with a clear diagnostic if no writable PMIC attribute exists, and restores original PMIC charging control on `SIGINT`/`SIGTERM` or daemon exit.
4. **Shared Budget Evaluator (`budgets.py`)**:
   - Evaluates Stage 1 benchmarks, Stage 2 profile sessions, and saved offline JSONL logs against a versioned JSON budget (`schema_version: 1`) supporting `max_mean_mw`, `max_peak_mw`, `max_mean_temp_c`, `max_peak_temp_c`, `min_voltage_now`, `min_samples`, `min_valid_mw_samples`, `min_valid_temp_samples`, `min_valid_voltage_samples`, `max_mean_delta_mw`, and `max_mean_delta_max_temp_c`.
   - Emits a structured `budget_verdict` payload with explicit `PASS` (exit `0`), `FAIL` (exit `1`), and `INSUFFICIENT_DATA` (exit `3`) verdicts (exit `2` reserved for invalid CLI or budget arguments).
   - Preserves ZERO-MOCK: missing or unreadable telemetry is never defaulted to `0` and triggers `INSUFFICIENT_DATA`.

## Guardrails

- **Opt-in required**: All entrypoints require `DECK_LAB_POWER_PROFILE=1`; otherwise they exit `0` with `STANDBY` (`STANDBY_OPT_IN_DISABLED`) and zero sysfs writes.
- **Chroot `/sys` detection**: Detects missing, empty, or unmounted `/sys` (since `boot/99-deck.sh:L482-L540` omits `/sys` in the Ubuntu chroot) and exits cleanly with `STANDBY` (`STANDBY_SYSFS_UNAVAILABLE`).
- **ZERO-MOCK**: Never synthesizes fake mW, thermal, `devfreq`, or PMIC readings.
- **OFFLINE-FIRST**: Python 3 standard library only; zero external network calls.
- **SELF-HEALING**: Catches all `OSError` and `PermissionError` failures, degrades cleanly to `STANDBY`, and always attempts baseline restoration on failure.
- **Single-writer safety**: Acquires a non-blocking `flock` lockfile before mutating governors or PMIC nodes and refuses concurrent writers with `STANDBY` (`STANDBY_LOCK_CONTENTION`).

## Unverified Hardware Assumptions

Until Stage 1 runs on-device on the TB-X704V:
1. Writable PMIC charging attributes (`charging_enabled`, `input_suspend`, `constant_charge_current_max`) remain unverified.
2. Writable `devfreq` controls (`governor`, `available_governors`, `min_freq`, `max_freq`) remain unverified.
3. `/sys` mount visibility inside the Ubuntu chroot remains unverified (`boot/99-deck.sh:L482-L540` omits `/sys`).

## Usage (on-device)

```sh
# 1. Stage 1 read-only capability probe + 5-minute real-signal baseline benchmark
DECK_LAB_POWER_PROFILE=1 python3 /root/deck/lab/power_profile/probe.py \
  --manifest-out /root/deck/lab/power_profile/out/capability_manifest.json \
  --benchmark-seconds 300 --interval 5

# 2. Stage 2 opt-in endurance profile with 10-minute deadman timer
DECK_LAB_POWER_PROFILE=1 python3 /root/deck/lab/power_profile/profiles.py \
  --profile recon_low_heat --deadman-seconds 600 --interval 5

# 3. Versioned 40%-80% tethered kiosk battery guard
DECK_LAB_POWER_PROFILE=1 python3 /root/deck/lab/power_profile/battery_guard.py \
  --low-pct 40 --high-pct 80 --interval 30

# 4. Inline budget gating on Stage 1 / Stage 2 runs (exit: 0=PASS, 1=FAIL, 2=INVALID, 3=INSUFFICIENT_DATA)
DECK_LAB_POWER_PROFILE=1 python3 /root/deck/lab/power_profile/probe.py \
  --benchmark-seconds 300 --interval 5 --budget /path/to/budget.json
DECK_LAB_POWER_PROFILE=1 python3 /root/deck/lab/power_profile/profiles.py \
  --profile recon_low_heat --deadman-seconds 600 --interval 5 --budget /path/to/budget.json

# 5. Offline soak log audit against Stage 1 and Stage 2 JSONL logs
python3 /root/deck/lab/power_profile/budgets.py \
  --budget /path/to/budget.json \
  --stage1-log /data/local/lab/power_profile/baseline_benchmark.jsonl \
  --stage2-log /data/local/lab/power_profile/profile_session.jsonl
```

## Graduation Criteria

Do **not** modify `deck/deck_server.py:L1055-L1077` or `boot/99-deck.sh:L482-L562` until a 60-minute on-device soak test passes with:
1. Zero `deck_watchdog.sh` restarts.
2. Zero `:8400` telemetry drops and uninterrupted `/dev/diag` capture.
3. Verified real mW and thermal savings from Stage 1/Stage 2 JSONL logs.
