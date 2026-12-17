# Ghost Deck ARM64 CPU Inference Lab (`deck/lab/`)

Isolated, offline-first ARM64 NEON CPU inference experiments for the **TB-X704V**
(MSM8953 Cortex-A53, Ubuntu 22.04.5 arm64 chroot, ~2.3 GB `MemAvailable` steady).

## Isolation & Guardrails

- **Strictly isolated** under `deck/lab/`. Do **not** add lab workers to `deck/deck_watchdog.sh`,
  do **not** touch `/dev/diag`, and do **not** modify `:8400` core telemetry endpoints.
- **Zero-mock & offline-first**: zero outbound network calls during model loading,
  transcription, or RF scoring. Missing WAV clips, models, binaries, or database rows
  return explicit `STANDBY` or `UNAVAILABLE` JSON (never synthetic transcripts or scores).
- **SHA-256 weight verification**: local quantized weights are verified against
  `deck/lab/models/checksums.sha256` (or `--model-sha256`) before execution.
- **Self-healing resource caps**: CPU threads pinned to `2–4`, `nice` priority applied
  (default `10`), hard `150 MB` peak `VmRSS` cap monitored via `/proc/<pid>/status`,
  and per-job timeout with clean process-group termination.

## Components

| File | Purpose |
|---|---|
| `runtime.py` | Shared thread clamping, offline env, SHA-256 verification, `/proc/<pid>/status` `VmRSS`, `/proc/meminfo` `MemAvailable`, `/sys/class/thermal/thermal_zone*` reader, and guarded subprocess runner. |
| `stt_runner.py` | Offline `whisper.cpp` (tiny int8) STT wrapper consuming real 16 kHz mono 16-bit PCM WAV clips from `/data/local/talk/` (`deck/talk_ptt.py`). |
| `rf_anomaly.py` | Pure-Python read-only (`?mode=ro`) RF anomaly scorer reading `/root/deck/rf.db` and optional `deck_state.json`/`lte_state.json` snapshots to score Wi-Fi RSSI anomalies, BSSID churn, and LTE cell changes. |
| `benchmark.py` | Multi-run (`--runs 10`) latency, peak `VmRSS`, pipeline RSS, `MemAvailable`, and CPU thermal benchmark harness evaluating hardware graduation gates. |

## Building ARM64 NEON `whisper.cpp` on TB-X704V

Build `whisper.cpp` offline (or transfer the compiled binary + quantized weights over USB/ADB):

```sh
# Inside the ARM64 chroot (or cross-compiled for aarch64):
cmake -B build -DGGML_NATIVE=ON -DBUILD_SHARED_LIBS=OFF
cmake --build build --config Release -j4
mkdir -p /root/deck/lab/bin /root/deck/lab/models
cp build/bin/whisper-cli /root/deck/lab/bin/whisper-cli

# Place quantized tiny int8 weights locally and record SHA-256:
sha256sum /root/deck/lab/models/ggml-tiny.en-q8_0.bin \
  > /root/deck/lab/models/checksums.sha256
```

## Usage

### 1. Offline Push-to-Talk STT
```sh
python3 deck/lab/stt_runner.py --latest --talk-dir /data/local/talk --threads 2 --max-rss-mb 150
```

### 2. Offline Read-Only RF Anomaly Scoring
```sh
python3 deck/lab/rf_anomaly.py --db /root/deck/rf.db --state /data/adb/edge-core/deck_state.json
```

### 3. 10-Run Hardware Benchmark & Graduation Gate Check
```sh
python3 deck/lab/benchmark.py --mode all --runs 10 --threads 2 --max-rss-mb 150 --out /tmp/lab_bench.json
```

## Hardware Graduation Gates

Do not integrate `deck/lab/` into `deck/deck_server.py` or `deck/rf_watchdog.py` until all three gates pass on TB-X704V hardware:
1. Real `deck/talk_ptt.py` WAV clips transcribe offline under `150 MB` peak RSS with total pipeline RSS under `350 MB`.
2. Ten back-to-back inference runs complete with zero OOM/RSS kills and safe CPU temperatures.
3. Cold-reboot soak test confirms zero regressions to `:8400` and `/dev/diag`.
