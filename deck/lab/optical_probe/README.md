# Ghost Deck Lab Spike: Two-Stage Optical Capability Probe & RF-Correlated Witness

Isolated, zero-mock R&D spike under `deck/lab/optical_probe/` for verifying onboard camera feasibility on the Lenovo Tab 4 10 Plus (`TB-X704V`, `MSM8953`, kernel `3.18.140`, LineageOS 18.1 + Ubuntu 22.04 chroot) and correlating low-rate optical luminance and frame-difference motion energy with `deck/rf_watchdog.py` alerts without modifying production daemons (`deck_watchdog.sh`, `/dev/diag`, `:8400`, `deck/rf_collector.py`, `deck/rf_watchdog.py`, or `boot/99-deck.sh`).

## Guardrails

- **Hardware feasibility first**: Stage A (`probe.py`) runs read-only without `DECK_LAB_OPTICAL_PROBE=1` to inspect `/dev/video*`, `/dev/media*`, `/sys/class/video4linux/*`, `dumpsys media.camera`, and `/sys/class/leds/*`, classifying camera ownership before attempting Stage B capture.
- **Opt-in gate**: Stage B (`witness.py`) requires `DECK_LAB_OPTICAL_PROBE=1`; otherwise it exits cleanly in `STANDBY` (`STANDBY_OPT_IN_REQUIRED`) with zero capture.
- **ZERO-MOCK**: Never synthesizes luminance values, motion energy scores, or placeholder frames. Absent hardware, permission errors, locked daemons, or stale helper files produce explicit `STANDBY_*` reason codes.
- **OFFLINE-FIRST**: Pure Python 3 standard library only; zero external network calls or cloud uploads.
- **SELF-HEALING & BOUNDED STORAGE**: Uses `deck/lab/runtime.py` (`LabInstanceLock`, `RotatingJsonlWriter`, `lab_runtime_dir`) for single-instance `flock` locking (`STANDBY_LOCK_CONTENDED` on duplicate launch, clean release on `SIGINT`/`SIGTERM`) and strict 10 MiB aggregate JSONL storage caps under `/data/local/lab/optical_probe/`. Stores only scalar luminance and motion metrics by default (no raw photographs or continuous video).

## Unverified On-Device Hardware Assumptions

Until Stage A runs on the live TB-X704V tablet, the following remain **unverified assumptions**:

1. Direct Ubuntu 22.04 chroot open/read permissions on `/dev/video*` and `/dev/media*` on TB-X704V (`MSM8953`, kernel `3.18.140`).
2. Qualcomm `msm_camera` V4L2 pixel format support (`YUYV`, `NV12`, `GREY`, `RGB24`) and `read(2)` vs. streaming ioctl support.
3. Android `mm-qcamera-daemon` / `cameraserver` sensor lock contention and Android Camera2 bind-mount helper availability.

## Usage (inside TB-X704V chroot)

### Stage A: Read-Only Capability Probe (no opt-in flag required)

```sh
python3 /root/deck/lab/optical_probe/probe.py --json \
  --output /data/local/lab/optical_probe/capability_report.json
```

### Stage B: Opt-In RF-Correlated Optical Witness

```sh
# Default auto-selection (V4L2 if confirmed readable, else Camera2 bind-mount bridge)
DECK_LAB_OPTICAL_PROBE=1 python3 /root/deck/lab/optical_probe/witness.py --interval 1.0

# Explicit backend selection
DECK_LAB_OPTICAL_PROBE=1 python3 /root/deck/lab/optical_probe/witness.py \
  --backend camera2_bridge \
  --bridge-dir /data/adb/edge-core/camera2_bridge
```

Outputs under `/data/local/lab/optical_probe/`:
- `optical_probe.lock` — single-instance `flock` file
- `optical_state.json` — atomic worker status snapshot
- `optical_samples.jsonl` — size-capped rotating scalar luminance & motion stream
- `optical_witness.jsonl` — size-capped rotating RF alert correlation records (`WATCHLIST_SEEN`, `NEW_BSSID`, `EVIL_TWIN`, `NEW_CELL`, `CELL_RECONFIG`, `PAGING_SPIKE`)

### Android Camera2 Bind-Mount Bridge Contract

Mirrors the `com.local.wifiscan` bind-mount pattern in `boot/99-deck.sh:L627-L634` and `deck/rf_collector.py:L173-L219`. An Android Camera2 helper writes bounded JSON (<= 512 KiB) atomically to `/data/adb/edge-core/camera2_bridge/optical_frame.json`:

```json
{
  "ts": 1766198400.25,
  "status": "LIVE",
  "camera_id": "0",
  "width": 16,
  "height": 12,
  "pixel_format": "CAMERA2_LUMA",
  "luma_grid": [120, 122, 118, "..."]
}
```

Alternatively, the helper may provide pre-computed scalar `mean_luma` (and optional `motion_energy`). Stale (`> 30s` by default), missing, or malformed files transition Stage B cleanly to `STANDBY_BRIDGE_STALE`, `STANDBY_BRIDGE_MISSING`, or `STANDBY_BRIDGE_INVALID`.

### Android Camera2 Bridge Helper (`android_helper/`)

An isolated, offline-first Android helper lives under `deck/lab/optical_probe/android_helper/` (`com.local.camera2bridge`). It uses `CameraManager` and `ImageReader` (`YUV_420_888`) to read **only** the Y (luminance) plane at 1 Hz, box-averages it to a `16x12` integer grid, and atomically writes `optical_frame.json` without requesting `INTERNET` permission or persisting raw photographs.

#### 1. Build the APK offline (host with Android SDK)

```sh
bash deck/lab/optical_probe/android_helper/build.sh
# Output: deck/lab/optical_probe/android_helper/build/camera2-bridge-debug.apk
```

The build script persists and reuses the debug signing keystore at `~/.ghostdeck-camera2-bridge/debug.keystore` (override with `KEYSTORE_PATH`) with `0600` permissions so rebuilt APKs keep a stable signing certificate for in-place upgrades.

#### 2. Install and grant camera permission on TB-X704V

```sh
adb install -r deck/lab/optical_probe/android_helper/build/camera2-bridge-debug.apk
adb shell pm grant com.local.camera2bridge android.permission.CAMERA
```

If the device already has an APK signed by an older ephemeral keystore, run `adb uninstall com.local.camera2bridge` once (and re-apply the manual bind-mount in step 3) before subsequent in-place `adb install -r` upgrades will succeed.

If `Camera2BridgeService` is started before `CAMERA` permission is granted (or while no Camera2 device is accessible), `Camera2LumaProducer` retries with capped exponential backoff (`5s -> 10s -> 15s` ceiling). Each retry re-checks permission and camera availability and refreshes `optical_frame.json` with an explicit `STANDBY_*` heartbeat so Stage B keeps reporting the true fault (e.g., `STANDBY_PERMISSION_DENIED` or `STANDBY_NO_CAMERA`) past the 30-second `STANDBY_BRIDGE_STALE` threshold while bounding standby `fsync` writes to at most 4 per minute. Granting `android.permission.CAMERA` at runtime via `adb shell pm grant` recovers capture to `LIVE` automatically within one retry interval (at most 15 seconds) without restarting `Camera2BridgeService`. Stopping or freezing the helper stops heartbeats and still fails over Stage B to `STANDBY_BRIDGE_STALE` after 30 seconds.

#### 3. Manual bind-mount setup (do **not** modify `boot/99-deck.sh` until graduation)

Mirror the `com.local.wifiscan` bind-mount pattern manually from a root Android shell:

```sh
adb shell su -c '
  APP_UID=$(stat -c %u /data/data/com.local.camera2bridge)
  mkdir -p /data/data/com.local.camera2bridge/files
  chown "$APP_UID:$APP_UID" /data/data/com.local.camera2bridge/files
  chmod 755 /data/data/com.local.camera2bridge/files
  mkdir -p /data/local/linux/data/adb/edge-core/camera2_bridge
  mount -o bind /data/data/com.local.camera2bridge/files /data/local/linux/data/adb/edge-core/camera2_bridge
'
```

#### 4. Launch and stop the 1 Hz Camera2 producer manually

```sh
# Start 1 Hz capture (optional extras: --es camera_id 0 --el interval_ms 1000)
adb shell su -c 'am start-foreground-service \
  -n com.local.camera2bridge/.Camera2BridgeService \
  -a com.local.camera2bridge.START'

# Verify optical_frame.json is updating inside the chroot
adb shell su -c 'cat /data/local/linux/data/adb/edge-core/camera2_bridge/optical_frame.json'

# Stop cleanly and release the Camera2 session
adb shell su -c 'am startservice \
  -n com.local.camera2bridge/.Camera2BridgeService \
  -a com.local.camera2bridge.STOP'

# Unmount manual bind-mount when finished with lab testing
adb shell su -c 'umount /data/local/linux/data/adb/edge-core/camera2_bridge'
```

### Real-Signal Verification (Offline)

1. Run Stage B in a lit room, cover the lens briefly (dark), uncover (lit), and wave a hand in front of the lens while an RF alert (`WATCHLIST_SEEN`, `NEW_BSSID`, `EVIL_TWIN`, `NEW_CELL`, `CELL_RECONFIG`, or `PAGING_SPIKE`) is active or replayed in `watchdog_state.json`.
2. Stop Stage B cleanly (`SIGINT`/`SIGTERM`), then run:

```sh
python3 /root/deck/lab/optical_probe/verify.py --json
```

## Graduation Criteria

Do **not** graduate optical witness hooks into `deck/rf_collector.py`, `deck/rf_watchdog.py`, `boot/99-deck.sh`, `deck/amap_es56.js`, or `deck/index.html` until all of the following pass on-device:

1. Stage A confirms a reliable capture backend (direct V4L2 or Android Camera2 bind-mount bridge) on the live TB-X704V.
2. Real-signal verification (`verify.py`) passes on-device for lens-covered vs. lit-room luminance delta, hand-wave motion energy spike, and RF alert correlation alignment.
3. A 30-minute soak test completes with zero crashes, RSS growth under 150 MB, and `/data/local/lab/optical_probe/` storage strictly within the `RotatingJsonlWriter` byte cap.
4. Production `:8400`, `/dev/diag`, and `deck_watchdog.sh` show zero downtime or lock contention during the soak test.
5. Cold-reboot recovery is verified on-device.
