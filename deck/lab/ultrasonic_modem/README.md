# Ultrasonic HF Probe & Half-Duplex FSK Modem (Lab Spike)

Isolated R3 Ultrasound Sideband lab package under `deck/lab/ultrasonic_modem/` targeting
TB-X704V (LineageOS 18.1 + Ubuntu 22.04 chroot). Uses Python 3 standard library only
(offline-first) and never modifies production services (`deck_watchdog.sh`, `/dev/diag`,
`rf_collector.py`, `amap_es56.js`, `index.html`, or `:8400`).

## Safety, Opt-In & Isolation

- **Explicit opt-in**: Hardware execution requires `DECK_LAB_ULTRASONIC_MODEM=1`.
  Without it, commands exit cleanly with a structured `STANDBY` JSON report.
- **PTT priority**: Coordinates non-blockingly with `/root/deck/alsa_pcm0c8.lock`
  (`deck/talk_ptt.py`) and yields immediately with `STANDBY_ALSA_BUSY` on contention
  or `SIGTERM`/`SIGINT`.
- **Single-instance & bounded storage**: Uses `LabInstanceLock` and
  `RotatingJsonlWriter` (10 MiB cap) under `/data/local/lab/ultrasonic_modem/`.
- **Zero-mock**: Never synthesizes fake PCM frames, SNR metrics, or decoded packets.
  Emits `STANDBY`, `STANDBY_NO_BINARY`, `STANDBY_ALSA_BUSY`, `STANDBY_UNSUPPORTED_RATE`,
  `STANDBY_LOCK_CONTENDED`, or `STANDBY_HF_UNUSABLE`.
- **Half-duplex default**: Stage 2 TX (`tinyplay`) and RX (`tinycap`) operate in
  simplex half-duplex turns within bounded 1.0–2.0 s windows.

## Unverified Hardware Assumptions

Tracked as `UNVERIFIED_ON_DEVICE` until Stage 1 runs on TB-X704V:

1. `codec_48khz_96khz_support`
2. `microphone_rolloff_above_18khz`
3. `speaker_rolloff_above_18khz`
4. `dual_mic_stereo_routing`
5. `concurrent_tinyplay_capture_duplex`

## Usage

### Stage 1: HF Characterization Sweep (16–22 kHz @ 500 Hz, 48/96 kHz)

```sh
DECK_LAB_ULTRASONIC_MODEM=1 python3 /root/deck/lab/ultrasonic_modem/hf_sweep.py
```

### Stage 2: Half-Duplex Packet Modem (BFSK / 4-FSK)

```sh
# Transmit (half-duplex via tinyplay)
DECK_LAB_ULTRASONIC_MODEM=1 python3 /root/deck/lab/ultrasonic_modem/modem.py tx \
  --modulation bfsk --fec hamming74 --text "SCOUT-ALERT-01"

# Receive (bounded 1.5 s window via tinycap)
DECK_LAB_ULTRASONIC_MODEM=1 python3 /root/deck/lab/ultrasonic_modem/modem.py rx \
  --modulation bfsk --fec hamming74 --window 1.5
```

## Real-Signal Verification & Graduation Criteria

1. Run Stage 1 on TB-X704V in a quiet room and confirm at least two 500 Hz-spaced
   carriers in 18.5–21.5 kHz exceed 10 dB SNR.
2. Transmit 100 framed packets across 0.3 m and 1.0 m air gaps with BER < 1e-3
   and PER < 5%.
3. Complete a 30-minute soak test with zero missed `deck/talk_ptt.py` triggers and
   zero orphaned `tinycap`/`tinyplay` processes before considering graduation.
