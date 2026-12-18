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
   - `lib/arm64-v8a/libmagiskinit.so`, `lib/arm64-v8a/libmagisk64.so`,
     `lib/armeabi-v7a/libmagisk32.so`, `assets/stub.apk` (data only; copied
     into the ramdisk, never executed on the host)
2. On the host: `KEEPVERITY=false KEEPFORCEENCRYPT=false PATCHVBMETAFLAG=false
   sh boot_patch.sh boot.img`
3. Verify: `/init` in the patched ramdisk equals magiskinit (~681 KB), and
   `overlay.d/sbin/{magisk32,magisk64,stub}.xz` are present.
4. `fastboot flash boot new-boot.img` — 0.5 s, boots clean, `su` works
   immediately (uid=0, Magisk 27.0).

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