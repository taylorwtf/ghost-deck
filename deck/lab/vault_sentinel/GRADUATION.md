# Vault Sentinel Lab Spike — Graduation Gates & Production Promotion Plan

Production promotion into `deck/lte_decode.py`, `deck/deck_server.py`, `deck/rf_watchdog.py`, and `boot/99-deck.sh` is **strictly blocked** until Gates 1–3 all pass with recorded on-device artifacts under `deck/lab/vault_sentinel/out/` and are verified via:

```sh
python3 /root/deck/lab/vault_sentinel/gates.py --json
```

---

## Gate 1 — On-Device Capability Preflight & Live Tamper Detection

- **Commands (inside TB-X704V chroot):**
  ```sh
  DECK_LAB_VAULT_SENTINEL=1 python3 /root/deck/lab/vault_sentinel/probe.py --preflight-only --json
  DECK_LAB_VAULT_SENTINEL=1 python3 /root/deck/lab/vault_sentinel/probe.py --seal-vault --json
  python3 /root/deck/lab/vault_sentinel/verify.py --tamper-check --json
  ```
- **Pass criteria:**
  - `out/latest_probe.json` confirms live on-device verification of `/dev/hwrng` (`live_read_ok == true`), `debugfs` tracepoints (`state == "DEBUGFS_READY"`), and `ring_manifest` (`accessible == true`).
  - `out/vault_ledger.db` (SQLite WAL with `synchronous=FULL`) seals at least **5 real completed ring segments** from `rf.db` `ring_manifest` using a `/dev/hwrng`-seeded offline HMAC-SHA256 key (`out/vault_key.json`, mode `0o600`).
  - `out/latest_tamper_check.json` reports `passed == true`, confirming zero false negatives on both a 1-byte ring file mutation and a 1-byte ledger row mutation.
  - Zero-mock compliance: `synthetic_records == 0`.

---

## Gate 2 — 20-Minute Tracepoint Sentinel Soak, CPU/RSS Budgets & Teardown

- **Command (inside TB-X704V chroot during active LTE/Wi-Fi capture):**
  ```sh
  DECK_LAB_VAULT_SENTINEL=1 python3 /root/deck/lab/vault_sentinel/probe.py --sentinel-seconds 1200 --json
  ```
- **Pass criteria:**
  - `out/latest_soak.json` reports `status == "PASS"` with `elapsed_sec >= 1200`.
  - Lab CPU overhead remains strictly below **2.0%** (`lab_cpu_pct < 2.0`).
  - Combined production + lab pipeline RSS remains strictly below **350 MB** (`peak_total_rss_mb < 350.0`) with zero OOM killer events (`new_oom_events == []`).
  - Clean tracepoint teardown verified: `enabled_after_teardown == 0` after normal completion and verified under `SIGTERM`/`SIGINT`.
  - Zero disturbance to `deck/deck_watchdog.sh`, `/dev/diag` (`lte_watch.py`), or `:8400` (`deck_server.py`).

---

## Gate 3 — Offline Chain & Path-Confinement Verification

- **Command:**
  ```sh
  python3 /root/deck/lab/vault_sentinel/verify.py --json
  ```
- **Pass criteria:**
  - Runs completely offline with zero network calls.
  - Confirms `>= 5` sealed segments with uninterrupted `seq` numbering, valid `prev_chain_hash` -> `chain_hash` linkage, valid HMAC-SHA256 signatures, valid `hwrng_nonce` values, and matching ring file sizes and SHA-256 digests under strict path confinement.

---

## Gate 4 — Production Promotion Blueprint (Blocked Until Gates 1–3 Pass)

Once `gates.py` reports `graduation_ready == true`, promote verified capabilities into production with minimal blast radius:

1. **`deck/lte_decode.py` (`L318-L330`, `ring_manifest` sealing)**
   - Keep existing `ring_manifest(path, size, sha, ts)` writes intact for backward compatibility.
   - Add an append-only `ring_ledger` table (or companion signed JSONL ledger) that chains each completed segment's `(path, size, sha256, prev_chain_hash, ts, hwrng_nonce)` and signs it with the `/dev/hwrng`-seeded offline key, degrading cleanly to `STANDBY_NO_HWRNG` if hardware entropy is absent.
2. **`deck/deck_server.py` (`L548-L626` vault endpoints & `L819-L857` telemetry)**
   - Extend `vault()` and `vault_verify()` (`/api/vault`, `/api/verify`) to surface chain-verification and HMAC signature status alongside existing path-confined chunked SHA-256 verification, preserving all existing `tests/test_vault_verify.py` contracts.
   - Extend `collect_telemetry_once()` (`L819-L857`) to include read-only `devfreq` snapshots and the latest bounded tracepoint sentinel status/anomaly summary when enabled.
3. **`deck/rf_watchdog.py` (kernel anomaly alerting)**
   - Consume bounded tracepoint anomaly records from the sentinel sidecar to emit correlated `KERNEL_ANOMALY` alerts alongside Wi-Fi and LTE rules, with strict cooldown throttling and zero synthetic alerts when `debugfs` is absent.
4. **`boot/99-deck.sh` (`L482-L540`, `prep()` chroot mounts)**
   - Add optional (non-fatal) read-only `/sys` and controlled `debugfs`/`tracefs` bind-mount steps using `mount_with_retry ... optional` so boot never fails if `debugfs` is unavailable on a given kernel build.
   - Verify `/dev/hwrng` permissions inside the chroot and keep `tests/test_boot_mounts.sh` passing.
