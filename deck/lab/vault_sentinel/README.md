# Dual Tracepoint Sentinel & Signed RF Vault Lab Spike (`deck/lab/vault_sentinel/`)

Isolated Python 3 standard-library R&D spike for validating two Lane E moonshots on the Lenovo TB-X704V (MSM8953 (Snapdragon 625), LineageOS 18.1, kernel `3.18.140`, Ubuntu 22.04 arm64 chroot) without modifying production daemons (`deck/deck_watchdog.sh`, `deck/deck_server.py`, `deck/lte_decode.py`, `deck/rf_watchdog.py`, `boot/99-deck.sh`, `boot/stage2-service.sh`, `/dev/diag`, or `:8400`).

## Architecture

1. **Read-Only Capability Preflight (`probe.py`)**:
   - Verifies chroot visibility and non-blocking readability of `/dev/hwrng`.
   - Inspects `/proc/mounts` for `debugfs`/`tracefs` and probes `/sys/kernel/debug/tracing/events` (with `/sys/kernel/tracing/events` fallback) for curated `irq`, `sched`, `net`, and `power` tracepoints.
   - Opens `/root/deck/rf.db` strictly read-only (`?mode=ro`) to check `ring_manifest` accessibility and ring directory readability.
   - Captures `cpufreq`, `devfreq`, and combined pipeline RSS (`< 350 MB`).
2. **Signed RF Archaeology Vault (`vault_ledger.py` + `verify.py`)**:
   - Anchors an offline 256-bit HMAC-SHA256 signing key (`out/vault_key.json`, mode `0o600`) seeded strictly from `/dev/hwrng`.
   - Seals newly completed `ring_manifest` segments into an append-only hash-chained SQLite WAL ledger (`out/vault_ledger.db`, `synchronous=FULL`) recording `seq`, `file_name`, `size`, streaming `sha256`, `prev_chain_hash`, `ts`, `hwrng_nonce`, `chain_hash`, and HMAC-SHA256 `signature`, with offline JSONL snapshot export (`verify.py --export-jsonl`) and legacy `vault_ledger.jsonl` verification/migration support.
   - Enforces strict path confinement (rejecting `..`, path separators, NUL bytes, symlinks via `O_NOFOLLOW`, non-regular files, and files above 256 MiB).
   - Standalone offline verifier (`verify.py`) checks chain continuity, signatures, and ring file digests, and supports non-destructive 1-byte tamper self-checks (`--tamper-check`).
3. **Bounded Tracepoint Sentinel (`sentinel.py`)**:
   - Monitors a curated low-overhead subset of kernel tracepoints:
     - `irq`: `irq_handler_entry`, `softirq_entry`
     - `sched`: `sched_switch`, `sched_wakeup`
     - `net`: `netif_rx`, `net_dev_xmit`
     - `power`: `cpu_frequency`, `cpu_idle`
   - Detects rate anomalies via a bounded sliding-window baseline and logs them with `cpufreq` and `devfreq` snapshots to `out/anomalies.jsonl` under an oldest-first rotation byte cap.
   - Guarantees self-healing teardown: disables every tracepoint enabled by the worker on normal exit, `SIGTERM`, or `SIGINT` and verifies zero lab tracepoints remain enabled.

## Guardrails

- **Opt-in required**: Must set `DECK_LAB_VAULT_SENTINEL=1`; otherwise `probe.py` exits `0`, reports `STANDBY_OPT_IN_DISABLED`, and writes zero synthetic records.
- **ZERO-MOCK**: Missing or busy kernel interfaces emit explicit `STANDBY_*` states (`STANDBY_OPT_IN_DISABLED`, `STANDBY_NO_HWRNG`, `STANDBY_NO_DEBUGFS`, `STANDBY_LOCK_CONTENTION`) and never fabricate entropy bytes, tracepoint counts, or kernel events.
- **OFFLINE-FIRST**: Python 3 standard library only; zero outbound network calls and no external key services.
- **SELF-HEALING**: Non-blocking exclusive `flock` (`out/vault_sentinel.lock`) and guaranteed tracepoint disable on exit, `SIGTERM`, or `SIGINT`.
- **Resource budgets**: Lab CPU overhead `< 2.0%`, combined production + lab RSS `< 350 MB`, bounded oldest-first rotation under `out/`.

## Unverified Hardware Assumptions

Until `probe.py` runs inside the TB-X704V Ubuntu chroot:
1. `/dev/hwrng` presence, permissions, and non-blocking entropy reads inside the chroot are unverified.
2. Host-to-chroot `debugfs` (`/sys/kernel/debug/tracing/events`) mount availability is unverified (`boot/99-deck.sh` currently mounts `/proc`, `/dev`, `/dev/pts`, and Wi-Fi sockets, omitting `/sys` and `debugfs`).
3. Curated tracepoint CPU overhead (`< 2%`) and `devfreq` sysfs visibility on kernel `3.18.140` are unverified until the 20-minute on-device soak completes.

## Optional Maintenance-Window Mount Instructions

`boot/99-deck.sh` and `boot/stage2-service.sh` are **not** modified by this lab spike. If `probe.py --preflight-only` reports `STANDBY_NO_DEBUGFS` inside the chroot, an operator may mount `/sys` and `debugfs` manually from the Android host shell during a maintenance window:

```sh
# From Android root shell (host side), assuming chroot at $CH=/data/local/ubuntu:
# 1. Read-only /sys bind mount (exposes cpufreq and devfreq safely)
mkdir -p "$CH/sys"
mount -o bind,ro /sys "$CH/sys"

# 2. Bind-mount host debugfs tracing into chroot (read-only for preflight;
#    remove ',ro' only during a supervised sentinel soak so enable/trace can be toggled)
mkdir -p "$CH/sys/kernel/debug"
mount -o bind,ro /sys/kernel/debug "$CH/sys/kernel/debug"

# Cleanup after maintenance window:
umount "$CH/sys/kernel/debug"
umount "$CH/sys"
```

## Usage (inside TB-X704V chroot)

```sh
# 1. Read-only capability preflight
DECK_LAB_VAULT_SENTINEL=1 python3 /root/deck/lab/vault_sentinel/probe.py --preflight-only --json

# 2. Seal completed ring_manifest segments into signed hash-chained ledger
DECK_LAB_VAULT_SENTINEL=1 python3 /root/deck/lab/vault_sentinel/probe.py --seal-vault --json

# 3. Standalone offline verification + non-destructive 1-byte tamper self-check
python3 /root/deck/lab/vault_sentinel/verify.py --tamper-check --json

# 4. Run 20-minute (1200s) bounded tracepoint sentinel soak
DECK_LAB_VAULT_SENTINEL=1 python3 /root/deck/lab/vault_sentinel/probe.py --sentinel-seconds 1200 --json

# 5. Evaluate graduation gates (Gates 1-4)
python3 /root/deck/lab/vault_sentinel/gates.py --json
```

See `GRADUATION.md` for Gate 1–4 promotion criteria.
