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
   `/data/misc/adb/adb_keys` (`0640`, `root:shell`, `u:object_r:adb_keys_file:s0`)
   before `adbd` accepts USB connections. Key rotation requires re-running
   `boot/patch-boot-adb-keys.sh` with the updated `adbkey.pub` and reflashing
   `boot.img` via `fastboot`.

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