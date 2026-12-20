# Ghost Deck Lab: Host USB ADB Prima `con_mode=4` Monitor Probe

## Purpose

Safely validate zero-rebuild raw 802.11 radiotap frame capture on the Lenovo
Tab 4 10 Plus (`TB-X704V`, `MSM8953`, `3.18.140` prima driver) without stranding
the tablet offline or triggering production daemon errors/backoff spikes.

## Safety Guardrails

1. **USB ADB Only**: `adb_monitor_probe.py` refuses to execute inside an SSH
   session (`SSH_CONNECTION`, `SSH_CLIENT`, `SSH_TTY`) or over Wi-Fi/TCP ADB
   (`host:port` or `_adb-tls-connect._tcp`). It requires a verified `usb:`
   descriptor in `adb devices -l`.
2. **Bounded Monitor Window**: Defaults to `30s` with a hard ceiling of `120s`.
3. **Detached On-Device Dead-Man Timer**: Launched via `nohup sh -c ... &`
   *before* writing `/sys/module/wlan/parameters/con_mode`. If the host probe is
   killed (`SIGKILL`) or the USB cable disconnects mid-window, the timer expires,
   restores `con_mode=0`, re-enables station Wi-Fi, and removes the lease file.
4. **Cooperative Daemon Lease (No Daemon Kills)**: Writes a time-bounded JSON
   lease to `/data/adb/edge-core/monitor_lease.json` (`deck/monitor_lease.py`):
   - `deck/rf_collector.py` skips `wpa_supplicant` and `dumpsys wifi` polling
     and writes `"wifi": "PAUSED_MONITOR_MODE"` to `deck_state.json`.
   - `deck/rf_watchdog.py` defers Home Assistant HTTP delivery cleanly without
     sending requests to `http://192.168.137.1:8123` or incrementing
     `_ha_consec_fails`.
   - Expired, missing, or malformed lease files **fail open** to normal station
     polling immediately.

## Usage

```sh
python3 deck/lab/wifi_monitor_probe/adb_monitor_probe.py \
  --duration 30 \
  --deadman-grace 10 \
  --output /tmp/monitor_probe_report.json
```

## Fallback Tier-1 Kernel Patch

If live WCN firmware or the stock `3.18.140` prima driver rejects `con_mode=4`,
the JSON report sets `fallback_patch.required = true` and points to:

- `deck/lab/wifi_monitor_probe/prima_con_mode4_fallback.patch` (targeting
  `lukaspieper/msm8953@f21bb40e154a`, ~30 LOC for the `WLAN_HDD_MONITOR` /
  `con_mode=4` switch gap).
