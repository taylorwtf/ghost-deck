# Reconstruction notes

How this node was rebuilt from a nearly-dead device. Written for reuse: the same
failure modes show up on any old Android repurposed as a Linux sensing node.

## Starting state

- Device had a partially-restored Ubuntu chroot from a previous life (Termux era).
- The `usr.tar` backup used for the restore was **incomplete**: it skipped
  `usr/lib/aarch64-linux-gnu` (libc + dynamic loader), `usr/lib/python3.10`
  (stdlib), and all of `/etc` (the `etc -> usr/etc` symlink pointed at a
  nonexistent directory).
- Result: every dynamically linked binary in the chroot failed silently
  (`chroot: exec /bin/sh: No such file or directory` — misleading, since sh
  existed; its loader/libc did not).
- Root was gone: stock LOS had no `su`, and the TWRP installer on the device
  froze at "Adding addon.d survival script" for both Magisk v27 and v31 zips
  (log frozen, adbd wedged, reboot ignored). The TWRP updater itself was the
  problem, not the Magisk version.

## Root: offline boot patch

The Magisk app's file-patch flow was also unusable (SAF picker couldn't show
`.img`), so root was installed without the phone UI at all:

1. Extract the v27 toolset from `Magisk-v27.0.apk`:
   - `lib/x86_64/libmagiskboot.so` -> `magiskboot` (run on any x86_64 Linux box)
   - `assets/boot_patch.sh` (offline Magisk patcher script required by `--magisk-dir`)
   - `lib/arm64-v8a/libmagiskinit.so`, `lib/arm64-v8a/libmagisk64.so`,
     `lib/armeabi-v7a/libmagisk32.so`, `assets/stub.apk` (data only; copied
     into the ramdisk, never executed on the host)
2. On the host, patch the stock `boot.img` with Magisk and bundle the operator's
   local `adbkey.pub` into `overlay.d` so unattended USB ADB survives `/data`
   wipes (keys are passed at build time and never committed to Git):
   ```sh
   sh boot/patch-boot-adb-keys.sh \
     --boot boot.img \
     --keys ~/.android/adbkey.pub \
     --magisk-dir /path/to/magisk-v27-tools \
     --out new-boot.img
   ```
   (If patching an already-Magisk-patched `boot.img`, omit `--magisk-dir` and
   pass `--magiskboot /path/to/magiskboot`.)
   Internally this runs `KEEPVERITY=false KEEPFORCEENCRYPT=false
   PATCHVBMETAFLAG=false sh boot_patch.sh boot.img` and then injects
   `overlay.d/init.deck_adb.rc`, `overlay.d/sbin/restore-adb-keys.sh`, and
   `overlay.d/sbin/deck_adb_keys` into `ramdisk.cpio`.
3. Verify the patched ramdisk before flashing (`magiskboot unpack new-boot.img`):
   - `/init` in the patched ramdisk equals `magiskinit` (~681 KB)
   - `overlay.d/sbin/{magisk32,magisk64,stub}.xz` are present
   - `overlay.d/init.deck_adb.rc`, `overlay.d/sbin/restore-adb-keys.sh`, and
     `overlay.d/sbin/deck_adb_keys` are present (`magiskboot cpio ramdisk.cpio
     "exists <path>"`)
4. `fastboot flash boot new-boot.img` — 0.5 s, boots clean, `su` works
   immediately (uid=0, Magisk 27.0), and `post-fs-data` restores
   `/data/misc/adb/adb_keys` (`0640`, `system:shell`, `u:object_r:adb_keys_file:s0`)
   before `adbd` accepts USB connections. Key rotation requires re-running
   `boot/patch-boot-adb-keys.sh` with the updated `adbkey.pub` and reflashing
   `boot.img` via `fastboot`.

## ADB key survival: adb_keys

Wiping `/data` or performing a factory reset deletes `/data/misc/adb/adb_keys`,
locking out unattended ADB access until the screen prompt can be accepted.

1. **Before any `/data` wipe or factory reset**, copy `/data/misc/adb/adb_keys`
   off the device:
   ```sh
   # on device (root shell):
   cp /data/misc/adb/adb_keys /data/local/tmp/adb_keys.bak
   chmod 0644 /data/local/tmp/adb_keys.bak
   # on host:
   adb pull /data/local/tmp/adb_keys.bak ./adb_keys.bak
   ```
2. **After the wipe** (from TWRP with `/data` mounted, or a root shell), push
   the key file back and restore its exact ownership, mode, and SELinux context:
   ```sh
   # on host:
   adb push ./adb_keys.bak /data/local/tmp/adb_keys
   # on device (root / TWRP shell):
   mkdir -p /data/misc/adb
   chown 1000:2000 /data/misc/adb
   chmod 02750 /data/misc/adb
   cp /data/local/tmp/adb_keys /data/misc/adb/adb_keys
   chown 1000:2000 /data/misc/adb/adb_keys
   chmod 0640 /data/misc/adb/adb_keys
   chcon u:object_r:adb_keys_file:s0 /data/misc/adb/adb_keys
   sync
   ```
3. Verify `ls -laZ /data/misc/adb/adb_keys` shows `1000:2000` (`system:shell`),
   `-rw-r-----` (`0640`), and `u:object_r:adb_keys_file:s0` before rebooting.

## Boot-log and pstore triage

After a failed boot, kernel panic, or watchdog crash, collect both kernel
persistence logs and the host boot-hook logs before the next reboot overwrites
them.

### Kernel and Android logs

Check `/sys/fs/pstore/` first — `console-ramoops` filenames vary across boots
and kernel builds (`console-ramoops` vs `console-ramoops-0`):

```sh
ls -la /sys/fs/pstore/
# Pull whichever console-ramoops* file is present (e.g. console-ramoops-0 or console-ramoops)
cp /sys/fs/pstore/console-ramoops* /data/local/tmp/ 2>/dev/null
cat /proc/last_kmsg > /data/local/tmp/last_kmsg.txt 2>/dev/null
dmesg > /data/local/tmp/dmesg.txt
logcat -d > /data/local/tmp/logcat.txt
```

Pull `/data/local/tmp/{console-ramoops*,last_kmsg.txt,dmesg.txt,logcat.txt}` off
the device with `adb pull` for offline triage.

### Host boot-hook, health state, and deck logs

| Log / state path (Android host) | Source | Contents |
|---|---|---|
| `/data/local/linux/root/deck/logs/deck.log` | `boot/99-deck.sh` (chroot path: `/root/deck/logs/deck.log`) | Magisk `service.d` mount prep, trust checks, PIL guard status, `deck_supervisor.py` and `sshd` relaunches |
| `/data/adb/edge-core/boot-health.state` | `boot/99-deck.sh` | Structured Stage 1 boot health state (`phase`, `status`: `RETRYING`/`DEGRADED`/`HUNG`/`HEALTHY`, `consecutive_failures`, `last_error`, `updated_utc`) |
| `/data/local/linux/root/deck/logs/pstore/` | `boot/99-deck.sh` (chroot path: `/root/deck/logs/pstore/`) | UTC-timestamped archive of `/sys/fs/pstore/{console,dmesg}-ramoops*` harvested on boot (bounded to 20 files) |
| `/data/adb/edge-core/stage2-boot.log` | `boot/stage2-service.sh` | Stage 2 boot hook: deck `:8400` wait gate, `hq_ftm` eviction, daemon launch PIDs |
| `/data/adb/edge-core/stage2-health.state` | `boot/stage2-service.sh` | Structured Stage 2 boot health state (`phase`, `status`: `DEGRADED`/`HEALTHY`, `consecutive_failures`, `last_error`, `updated_utc`) |
| `/data/local/linux/root/deck/logs/deck.log` | `boot/stage2-service.sh` | Stdout/stderr of chroot daemons (`lte_watch`, `rf_collector`, `rf_watchdog`, `usb_pull`, `lte_decode`) |
| `/data/adb/a506_zap/pil_guard.log` | `boot/10-a506-zap-pil.sh` | Early-boot `post-fs-data.d` PIL guard log (manifest verification, `/firmware/image` restore events, trust errors) |
| `/data/adb/a506_zap/pil_status` | `boot/10-a506-zap-pil.sh` | Persisted latest PIL guard result (`status=<...> detail=<...>`), also echoed into `deck.log` by `boot/99-deck.sh` |

## Chroot repair

The pristine source used for repair was a full Ubuntu 22.04 arm64 rootfs kept
as a backup (`ubuntu-base-22.04.5-base-arm64`). Three targeted additions,
never a wholesale `/usr` clobber (the deck's own files and pip deps are not in
the pristine base):

1. `usr/lib/aarch64-linux-gnu` — libc.so.6, ld-linux-aarch64.so.1, and 90
   soname symlinks. All survived a ustar tar; long-target symlinks that got
   dropped were only python `.dpkg-new` temps.
2. `usr/lib/python3.10` — stdlib (os.py, encodings, lib-dynload incl.
   `_sqlite3`).
3. `/etc` — replace the broken `etc -> usr/etc` symlink with the real tree
   (passwd, group, shadow, ssh host keys, sshd_config).

Tar format notes: macOS bsdtar does not support `--format=gnu`; default
format works if symlink targets are <100 chars (ustar). Push tarballs to
`/data/local/tmp` — `/data/media/0` is not writable for adb push under su.

## Chroot runtime requirements (the part that kills naive restores)

A chroot launched from Android has **none** of these; each failure is silent
in different ways:

| Requirement | Symptom when missing |
|---|---|
| `mount -t proc proc $CH/proc` | pgrep/setsid die: `Error: /proc must be mounted` (rc=102) |
| `mount -o bind /dev $CH/dev` | `cannot create /dev/null: Directory nonexistent`; deck needs /dev/diag too |
| `mount -t devpts devpts $CH/dev/pts` | no ptys (sshd) |
| bind `/data/misc/wifi/sockets` into chroot | wpa ctrl socket unreachable (wifi panel STANDBY) |
| explicit `PATH=/usr/bin:/bin:/usr/sbin:/sbin` in chroot commands | `setsid: not found` (chroot does not inherit Android PATH) |

None of these survive reboot. `boot/99-deck.sh` (Magisk `service.d`) runs an
idempotent `prep()` before every watchdog iteration, so a cold reboot restores
the full stack with no manual steps. Verified by an actual reboot cycle: all
daemons, listeners, and the web UI came back on their own.

## Modem partition reflash trap (`a506_zap` GPU firmware / PIL)

On TB-X704V (`MSM8953`, Adreno 506), flashing the `modem` partition overwrites
`/firmware/image`, including the Adreno 506 zap shader firmware segments:
`a506_zap.mdt`, `a506_zap.b00`, `a506_zap.b01`, and `a506_zap.b02`. If the
reflashed `modem` image ships a mismatched `a506_zap` set (instead of the
expected msm-variant files), the kernel PIL loader fails during early boot and
the tablet hangs at the boot logo before KGSL initialization — even when `/data`
and `boot.img` are completely healthy.

### Staged bundle layout (never commit blobs to git)

Proprietary Qualcomm firmware binaries are **not** stored in git. Stage your
verified msm-variant segments and SHA-256 manifest in a root-owned directory on
the device (use `boot/a506_zap.sha256.template` as the format reference):

```text
/data/adb/a506_zap/                    # root:root, chmod 0700
├── a506_zap.mdt                       # root:root, chmod 0644
├── a506_zap.b00                       # root:root, chmod 0644
├── a506_zap.b01                       # root:root, chmod 0644
├── a506_zap.b02                       # root:root, chmod 0644
└── a506_zap.sha256                    # root:root, chmod 0644
```

Generate the manifest from regular files on your workstation (never use
`adb shell dd` block reads on TB-X704V):

```sh
sha256sum a506_zap.mdt a506_zap.b00 a506_zap.b01 a506_zap.b02 > a506_zap.sha256
```

### Early-boot hook deployment (`post-fs-data.d`)

Deploy `boot/10-a506-zap-pil.sh` to `/data/adb/post-fs-data.d/10-a506-zap-pil.sh`
(`chown 0:0`, `chmod 0755`). During Magisk `post-fs-data` (before GPU driver
init), the hook:

1. Verifies `/data/adb/a506_zap` and `a506_zap.sha256` trust (root-owned, not a
   symlink, not group/world-writable).
2. Checks both PIL search paths (`/firmware/image` and `/vendor/firmware`) for
   all four `a506_zap` segments against the manifest.
3. Exits read-only without remounting `/firmware` when all four segments already
   match.
4. When any segment in `/firmware/image` is missing or mismatched, verifies the
   staged backup against the manifest first (failing closed on any mismatch or
   symlink), remounts `/firmware` `rw`, copies the four segments atomically with
   `0644` and `root:root`, runs `restorecon` if available, remounts `/firmware`
   `ro`, and logs to `/dev/kmsg` and `/data/adb/a506_zap/pil_guard.log`.

`boot/99-deck.sh` (`service.d`) records the persisted PIL guard status and live
`/firmware/image` segment presence into `/data/local/linux/root/deck/logs/deck.log`
and `/dev/kmsg` on every boot for post-boot diagnostics.

### Host-assisted modem reflash and recovery

Use the host wrapper script when flashing a modem image:

```sh
sh boot/flash-modem.sh --manifest /path/to/a506_zap.sha256 /path/to/modem.img
```

To verify that the staged bundle and `post-fs-data.d` hook are intact on a live
device without flashing:

```sh
sh boot/flash-modem.sh --verify-only
```

If a tablet is already stuck at the boot logo after a modem reflash without the
hook staged, boot TWRP / recovery with `adb`, push the verified msm-variant
`a506_zap.{mdt,b00,b01,b02}`, `a506_zap.sha256`, and `boot/10-a506-zap-pil.sh`
into `/data/adb/a506_zap/` and `/data/adb/post-fs-data.d/`, set ownership/modes
(`0700` dir, `0644` firmware/manifest, `0755` hook), and reboot so the hook
restores `/firmware/image` automatically.

<a id="gpu-firmware-recovery-a506_zap-logo-hang"></a>
### Manual fallback: direct `/firmware/image` restore (without `10-a506-zap-pil.sh`)

After the Dec-18 incident, a hang at the Lenovo boot logo following a `modem`
partition reflash was traced to a **GPU firmware (`a506_zap`) mismatch**, not
`/data` corruption. Do **not** wipe `/data` when this happens — if
`10-a506-zap-pil.sh` is not staged, restore the `msm`-variant blobs in
`/firmware/image` directly from TWRP or an accessible root shell:

1. Inspect the `a506_zap` PIL files in `/firmware/image` (`a506_zap.mdt`,
   `a506_zap.b00`, `a506_zap.b01`, `a506_zap.b02`, and any accompanying
   segments):
   ```sh
   ls -la /firmware/image/a506_zap*
   sha256sum /firmware/image/a506_zap*
   ```
   Compare sizes and checksums against the known-good `msm`-variant copy
   archived for `TB-X704`.
2. `/firmware` mounts **read-only by default**; remount it read-write before
   restoring the `msm`-variant `a506_zap` PIL files (push the backup set to
   `/data/local/tmp/a506_zap/` first):
   ```sh
   mount -o remount,rw /firmware
   cp /data/local/tmp/a506_zap/a506_zap.* /firmware/image/
   chmod 0644 /firmware/image/a506_zap.*
   sync
   mount -o remount,ro /firmware
   ```
3. Re-verify `sha256sum /firmware/image/a506_zap*` and reboot. Re-apply this
   `msm`-variant copy after **any** future `modem` partition reflash (or deploy
   `boot/10-a506-zap-pil.sh` above to automate it).

## Other traps worth recording

- `adb shell` block reads are unreliable on this device (dd of the boot
  partition returned the empty-input hash; by-name variants disagreed). Hash
  offline images instead.
- Windows `&`-chaining inside ssh breaks mid-chain; one action per ssh call.
- `pkill -f "pattern"` inside a script kills the script itself when the
  pattern appears in its own command line. Use a `/proc` scan with a bracketed
  pattern.
- Wake a sleeping display with `KEYCODE_WAKEUP`; `KEYCODE_POWER` toggles and
  a lock-pattern screen blocks all UI taps until swiped.
- toybox `tar` on the device rejects GNU pax headers; repack as ustar.
  toybox `find -type l` segfaults on some trees; use direct `ls`.
- Magisk app "Ramdisk Yes" on the home card is display state only — verify
  actual root with `su` and `/data/adb`, not the app UI.

## BCB hygiene and recovery

An aborted TWRP flash on `TB-X704V` (such as the addon.d freeze above) can
leave a stale `boot-recovery` command in the `misc` partition's 2048-byte
Bootloader Control Block (`bootloader_message`), trapping the tablet in a
recovery bootloop across cold reboots. Because `adb shell` block reads on this
device can silently return empty data and `by-name` symlinks can disagree, ad-hoc
manual `dd` clears are error-prone.

### Automated boot-time hygiene (`boot/bcb_hygiene.sh`)

Deploy `boot/bcb_hygiene.sh` to `/data/adb/bcb_hygiene.sh` (`root:root`, mode
`0700` — outside `/data/adb/service.d/` so Magisk does not run it directly).
`boot/99-deck.sh` verifies it with `verify_trusted_script` and launches it once
per boot in the background so chroot mounts, `deck_supervisor.py`, and `sshd`
never block:

1. Waits for `getprop sys.boot_completed` to equal `1` (bounded timeout,
   fail-closed).
2. Resolves `/dev/block/bootdevice/by-name/misc` to its canonical block device,
   checks agreement with `/dev/block/by-name/misc` if present, verifies `uid=0`,
   and validates partition size (`2048` bytes to `8 MiB`, rejecting `boot`,
   `system`, or `userdata`).
3. Reads exactly 2048 bytes and rejects short/empty reads or the empty-input
   SHA-256 hash.
4. Inspects the 32-byte `command` field at offset `0`:
   - Empty (`0x00` * 32): logs `CLEAN` and exits with zero writes.
   - `boot-recovery` or `bootonce-bootloader`: backs up the original 2048-byte
     header to `/data/adb/bcb_backup/bcb-header-<UTC>-<sha12>.bin` (root-owned
     `0700` directory verified by `verify_trusted_dir`), zeros **only** the
     first 2048 bytes in place (`conv=notrunc`), calls `sync`, re-reads the
     header, and logs before/after SHA-256 hashes to `deck.log` and `/dev/kmsg`.
   - Any other command: logs `REFUSED` and exits with zero writes.

<a id="recovery-bootloop-misc-and-bcb"></a>
### Manual fallback: inspecting and clearing `misc` without `bcb_hygiene.sh`

If a device is trapped in a recovery bootloop and `boot/bcb_hygiene.sh` is not
staged, clear the stale `boot-recovery` command manually from TWRP or a root
shell.

> **Warning:** Never wipe or zero `misc` blindly without first inspecting its
> contents and saving a full backup off-device. Beyond the BCB header, `misc`
> can hold device- or carrier-specific metadata.

1. Inspect the BCB header in `/dev/block/bootdevice/by-name/misc` for a stale
   `boot-recovery` string (write to a file on-device rather than piping raw
   block data over `adb shell` stdout):
   ```sh
   dd if=/dev/block/bootdevice/by-name/misc of=/data/local/tmp/misc_head.bin bs=4096 count=1
   strings /data/local/tmp/misc_head.bin | head -n 20
   ```
2. Back up the full `misc` partition before modifying anything, and pull the
   backup off the device:
   ```sh
   dd if=/dev/block/bootdevice/by-name/misc of=/data/local/tmp/misc.bak bs=4096
   # from the host:
   adb pull /data/local/tmp/misc.bak ./misc.bak
   ```
3. Once `boot-recovery` is confirmed in the BCB header (first 32 bytes =
   `command`, first 2048 bytes = `bootloader_message`), clear the stale command
   region without wiping the rest of the partition, then sync and reboot:
   ```sh
   dd if=/dev/zero of=/dev/block/bootdevice/by-name/misc bs=1 count=32 conv=notrunc
   sync
   reboot
   ```
   (If a stale recovery argument payload remains in the `bootloader_message`
   struct, zero the first 2048 bytes with `bs=2048 count=1 conv=notrunc` instead
   after verifying the backup.)

### Manual restore from backup

If you ever need to restore a backed-up 2048-byte BCB header (as `root` on the
Android host):

```sh
# 1. Verify the backup size (must be 2048 bytes) and SHA-256
ls -la /data/adb/bcb_backup/
sha256sum /data/adb/bcb_backup/bcb-header-<timestamp>-<sha12>.bin

# 2. Verify canonical misc target before writing
MISC=$(readlink -f /dev/block/bootdevice/by-name/misc)
blockdev --getsize64 "$MISC"

# 3. Restore ONLY the first 2048 bytes in place and verify
dd if=/data/adb/bcb_backup/bcb-header-<timestamp>-<sha12>.bin \
   of="$MISC" bs=2048 count=1 conv=notrunc && sync
dd if="$MISC" bs=2048 count=1 2>/dev/null | sha256sum
```

## Tethered USB pull authentication (`usb_pull.py` + `C:\diag\cap_sync.ps1`)

`deck/usb_pull.py` enforces fail-closed mutual shared-token authentication over
`http://127.0.0.1:8099/` (`adb reverse tcp:8099 tcp:8099`) before downloading
`.pcap` or `.dlf` captures from the tethered Windows capture host (i9).

### Automatic tablet provisioning and read-only chroot mount (`boot/99-deck.sh` + `boot/stage2-service.sh`)

During stage-1 boot (`boot/99-deck.sh` `prep()`, before `deck_supervisor.py`
starts) and stage-2 boot (`boot/stage2-service.sh`), the tablet provisions a
dedicated root-only (`0700`) host directory `/data/adb/edge-core/usb-pull-auth`
and creates `/data/adb/edge-core/usb-pull-auth/usb_pull_token` with a random
32-byte hex secret (`root:root`, mode `0600`) whenever the file does not already
exist. If a trusted legacy token exists at `/data/adb/edge-core/usb_pull_token`,
it is migrated atomically into `/data/adb/edge-core/usb-pull-auth/usb_pull_token`.
Existing regular token files are preserved across reboots, and symlinks, non-root
owners, or group/world-writable directories/files are rejected fail-closed.

`boot/99-deck.sh` `prep()` then bind-mounts `/data/adb/edge-core/usb-pull-auth`
onto `$CH/data/adb/edge-core/usb-pull-auth` and remounts the chroot target
read-only (`-o remount,ro,bind`). This keeps host boot files isolated from the
chroot, prevents chroot processes from modifying the token directory, and lets
atomic host-side token rotations become visible inside the chroot immediately
without remounting.

### One-time token sync to the tethered host (`C:\diag\cap_sync.ps1`)

After the first boot on a newly provisioned tablet (or whenever you intentionally
reprovision `/data/adb/edge-core/usb-pull-auth/usb_pull_token`), copy the shared
secret once to the tethered Windows capture host so `C:\diag\cap_sync.ps1` and
`usb_pull.py` share the same key:

```powershell
# 1. Read the root-only token provisioned on the tablet over USB ADB
$token = (adb shell su -c "cat /data/adb/edge-core/usb-pull-auth/usb_pull_token").Trim()
if (-not $token) { throw "Failed to read usb_pull_token from tablet" }

# 2. Write the token to C:\diag\usb_pull_token with restricted NTFS permissions
New-Item -ItemType Directory -Force -Path C:\diag | Out-Null
[System.IO.File]::WriteAllText("C:\diag\usb_pull_token", "$token`n", [System.Text.UTF8Encoding]::new($false))
icacls C:\diag\usb_pull_token /inheritance:r /grant:r "SYSTEM:(R,W)" "Administrators:(F)"

# 3. Restart the tethered capture task so C:\diag\cap_sync.ps1 loads the synced token
#    (or pass the token via the USB_PULL_TOKEN environment variable for the task)
```

`C:\diag\cap_sync.ps1` must authenticate every HTTP response using the shared
token and serve a JSON manifest at `http://127.0.0.1:8099/manifest.json`:

- Verify incoming client headers `X-USB-Pull-Nonce` and `X-USB-Pull-Auth`
  (`HMAC-SHA256(token, "REQ:<path>:<nonce>")`).
- Return `X-USB-Pull-Auth: HMAC-SHA256(token, "RESP:<path>:<nonce>")` (preferred)
  or `X-USB-Pull-Token: <token>` on every response.
- Generate and atomically replace `C:\diag\ring\manifest.json` whenever a
  capture window finishes or rotates, listing only finished `.pcap` and `.dlf`
  files with their exact byte sizes and SHA-256 digests:

```powershell
# Atomic manifest generation in C:\diag\cap_sync.ps1 after capture rotation
function Write-CaptureManifest {
    param([string]$RingDir = "C:\diag\ring")
    $entries = @()
    Get-ChildItem -Path $RingDir -File | Where-Object {
        $_.Name -match '^[A-Za-z0-9._-]+\.(pcap|dlf)$'
    } | Sort-Object Name | ForEach-Object {
        $hash = (Get-FileHash -Path $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
        $entries += [ordered]@{
            name   = $_.Name
            size   = [int64]$_.Length
            sha256 = $hash
        }
    }
    $manifest = [ordered]@{
        version = 1
        files   = $entries
    } | ConvertTo-Json -Depth 4
    $tmpPath = Join-Path $RingDir "manifest.json.tmp"
    $dstPath = Join-Path $RingDir "manifest.json"
    [System.IO.File]::WriteAllText($tmpPath, $manifest, [System.Text.UTF8Encoding]::new($false))
    Move-Item -Path $tmpPath -Destination $dstPath -Force
}
```

### Inspecting USB pull auth health

Operators can inspect USB pull status without SSH via the authenticated deck
`readf` action (`edge-core/usb_pull_state.json`).
`/data/adb/edge-core/usb-pull-auth/usb_pull_token` is never allowlisted for
`readf` and remains root-only (`0600`/`0400`):

- `"status": "ok"` — mutual auth and manifest validation succeeded and pulls are active.
- `"status": "degraded"` — manifest was valid, but one or more files failed
  SHA-256, size, framing, or ring-capacity checks (see `errors`,
  `sha256_mismatches`, `size_mismatches`, and `last_error`).
- `"status": "manifest_error"` — `/manifest.json` returned HTML (e.g., stale
  `adb reverse` tunnel), non-JSON, an oversized body, or a schema/entry
  violation (see `manifest_errors` and `last_error`).
- `"status": "channel_down"` — token is loaded, but `127.0.0.1:8099` is
  unreachable or the host failed mutual auth (check `adb reverse tcp:8099 tcp:8099`
  and confirm `C:\diag\cap_sync.ps1` has the matching token).
- `"status": "auth_unconfigured"` — `usb_pull.py` failed closed because
  `USB_PULL_TOKEN` is unset and `/data/adb/edge-core/usb-pull-auth/usb_pull_token`
  is missing, empty, symlinked, or overly permissive (also logged once per
  transition to `/root/deck/logs/deck.log`).

