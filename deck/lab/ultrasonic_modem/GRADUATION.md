# Ultrasonic Modem Lab Spike — Graduation Gates & Production Promotion Plan

Production promotion is **strictly blocked** until all prerequisite on-device gates (Gates 1–3) pass with recorded artifacts under `/data/local/lab/ultrasonic_modem/` and are verified via:

```sh
python3 /root/deck/lab/ultrasonic_modem/gates.py --json
```

---

## Gate 1 — Stage 1 HF Passband Characterization Sweep
- **Command:**
  ```sh
  DECK_LAB_ULTRASONIC_MODEM=1 python3 /root/deck/lab/ultrasonic_modem/hf_sweep.py
  ```
- **Pass criteria:**
  - `hf_sweep_report.json` records `status == "OK"` and `passband.usable == true`.
  - At least **2 usable 500 Hz-spaced carriers** in the `18.5–21.5 kHz` band exceed `10 dB` SNR on-device.
  - Non-blocking `/root/deck/alsa_pcm0c8.lock` coordination yields immediately (`STANDBY_ALSA_BUSY`) whenever `deck/talk_ptt.py` is active.

---

## Gate 2 — Stage 2 Half-Duplex Packet Decode Verification
- **Command:**
  ```sh
  # Transmit (half-duplex via tinyplay)
  DECK_LAB_ULTRASONIC_MODEM=1 python3 /root/deck/lab/ultrasonic_modem/modem.py tx \
    --modulation bfsk --fec hamming74 --text "SCOUT-ALERT-01"

  # Receive (bounded 1.5 s window via tinycap)
  DECK_LAB_ULTRASONIC_MODEM=1 python3 /root/deck/lab/ultrasonic_modem/modem.py rx \
    --modulation bfsk --fec hamming74 --window 1.5
  ```
- **Pass criteria:**
  - At least **1 authentic CRC-16 verified packet** (`stage == "stage2_modem_rx"`, `decoded == true`, `crc_ok == true`, `status == "OK"`) is decoded offline and recorded in `ultrasonic_modem.jsonl`.
  - Zero-mock compliance: missing binaries, contended ALSA locks, or disabled opt-in report `STANDBY_*` with zero synthetic packets.
  - Zero orphaned `tinycap`/`tinyplay` child processes after bounded 1.0–2.0 s capture windows.

---

## Gate 3 — 20-Minute Memory & Stability Soak
- **Command (run alongside active lab tests and normal production stack):**
  ```sh
  python3 /root/deck/lab/ultrasonic_modem/soak.py --samples 21 --interval 60
  ```
- **Pass criteria:**
  - Combined production + lab pipeline RSS remains strictly under **350 MB** across the full 20-minute window (`elapsed_sec` / `duration_nominal_sec >= 1200`).
  - Zero OOM killer events (`new_oom_events == []`) and zero missed `deck/talk_ptt.py` triggers or restarts of `deck_watchdog.sh`, `/dev/diag`, or `:8400`.
  - Artifact recorded at `latest_soak.json` with `status == "PASS"`.

---

## Gate 4 — Production Promotion Blueprint (Blocked Until Gates 1–3 Pass)

Once `gates.py` reports `graduation_ready=True`, promote verified ultrasonic sideband capabilities into production with minimal blast radius:

1. **`deck/talk_ptt.py`**
   - Maintain strict PTT priority on `/root/deck/alsa_pcm0c8.lock` so voice PTT always preempts ultrasonic TX/RX windows cleanly.
2. **`deck/rf_collector.py`**
   - Surface optional non-blocking ultrasonic sideband state from `/data/local/lab/ultrasonic_modem/` (degrading cleanly to `STANDBY` when absent).
3. **`deck/index.html`**
   - Add an optional offline sideband status badge consuming local `/api/stage2` telemetry with zero external network dependencies.
