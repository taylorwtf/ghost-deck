# Ghost Deck Lab Spike: Two-Stage USB Gadget Probe with Deadman-Switch Rollback

## Purpose

On the Lenovo TB-X704V (kernel `3.18.140-lineageos-gf21bb40e154a`), 24 USB gadget
functions are compiled into the legacy `/sys/class/android_usb/android0/` sysfs
interface (`USB_CONFIGFS` and `f_hid` are disabled). Production `deck/rndis_keep.py`,
`boot/99-deck.sh`, and `boot/stage2-service.sh` never inventory or compose these
functions, leaving operators unable to test offline USB storage, serial consoles, or
NMEA output without risking the ADB / RNDIS control plane.

`deck/lab/usb_gadget_probe/` is an isolated, Python 3 stdlib-only, two-stage R&D probe
(with a small POSIX shell helper for Android root shell) that safely inventories
exposed USB gadget functions in Stage 1 and—only when explicitly opted in—validates
allowlisted composite USB profiles in Stage 2 under an independent deadman-switch
rollback timer without modifying or disturbing `deck/rndis_keep.py`, `boot/99-deck.sh`,
`boot/stage2-service.sh`, `deck/deck_watchdog.sh`, `/dev/diag`, or `:8400`.

## Safety & Opt-In Guards

- **Two-stage separation**:
  - **Stage 1 (strictly read-only inventory)**: Reads `/sys/class/android_usb/android0/`
    attributes (`functions`, `enable`, `state`, `idVendor`, `idProduct`, `bDeviceClass`)
    and `f_*` subdirectories, checks `getprop sys.usb.config` / `sys.usb.state` when
    available, inspects `rndis0` link and `10.77.77.2` status, and scans `/proc` for
    active `/dev/diag` holders (`lte_watch.py`). Performs **zero** sysfs writes, writes
    an atomic JSON report to `/data/adb/edge-core/usb_gadget_lab_report.json`, and exits
    cleanly with `STANDBY_SYSFS_ABSENT` or `STANDBY_OPT_IN_REQUIRED`.
  - **Stage 2 (opt-in composite probe)**: Strictly gated behind
    `DECK_LAB_USB_GADGET_PROBE=1`, an explicit `--profile` argument from the strict
    allowlist, active DIAG checks, and a non-blocking exclusive `flock` on
    `/data/adb/edge-core/usb_gadget_lab.lock` opened with `O_NOFOLLOW`.
- **Strict profile allowlist & mandatory `adb`**:
  - Allowed profiles: `rndis,adb`, `rndis,adb,acm`, `rndis,adb,mass_storage`,
    `rndis,adb,serial`, `rndis,adb,gps`, `mtp,adb`, `mtp,adb,acm`.
  - Any profile that omits `adb`, includes `diag`, is outside the allowlist, or
    references a function absent from Stage 1 `f_*` inventory is rejected with
    `STANDBY_UNSAFE_PROFILE` before any write.
- **DIAG / `lte_watch.py` contention guard**:
  - Rejects Stage 2 with `STANDBY_DIAG_ACTIVE` whenever `diag` is active in
    `sys.usb.config` or `android0/functions`, or `/dev/diag` is held by `lte_watch.py`
    (or any active process in `/proc`).
- **Deadman-switch rollback**:
  - Snapshots baseline `functions`, `idVendor`, `idProduct`, `enable`, and
    `sys.usb.config` before any sysfs write.
  - Arms an independent rollback timer (default `30` seconds, capped at `120` seconds)
    and installs `SIGTERM` / `SIGINT` handlers.
  - Automatically restores baseline `functions`, `idVendor`, `idProduct`, and `enable` on
    timeout, `SIGTERM`, `SIGINT`, or error, and unlinks/releases the lockfile with zero
    orphaned lockfiles.
- **ZERO-MOCK, OFFLINE-FIRST, SELF-HEALING & RSS budget**:
  - Python 3 standard library only, zero network calls, zero synthetic USB states or
    fake device paths.
  - Explicit standby codes: `STANDBY_OPT_IN_REQUIRED`, `STANDBY_SYSFS_ABSENT`,
    `STANDBY_LOCK_CONTENDED`, `STANDBY_DIAG_ACTIVE`, `STANDBY_UNSAFE_PROFILE`,
    `STANDBY_PERMISSION_DENIED`.
  - Peak RSS remains well below 30 MB (preserving the 350 MB combined deck ceiling).

## Unverified Hardware Assumptions

Until an operator executes both stages on the TB-X704V device, the following remain
**unverified hardware assumptions**:

1. Exact exposed function directory names among the 24 compiled-in kernel roles under
   `/sys/class/android_usb/android0/f_*` on `3.18.140-lineageos-gf21bb40e154a`,
   including whether `adb` is backed by `f_adb` or `f_ffs`.
2. Exact device node paths created by composite functions on-device (e.g., `/dev/ttyGS*`
   for `acm`/`serial`, or `f_gps` NMEA node paths).
3. Whether Android `init` (`sys.usb.config` property triggers) overwrites direct writes
   to `/sys/class/android_usb/android0/` during a bounded probe window.
4. Whether `/sys` is visible inside the Ubuntu chroot (`boot/99-deck.sh:L482-L539` omits
   `/sys` bind-mounting, so Stage 1 inside the chroot may report `STANDBY_SYSFS_ABSENT`
   until executed from Android root shell via `android_probe.sh`).

## Real-Signal On-Device Verification Plan

### Option A: Inside Ubuntu chroot (when `/sys` is mounted)

```sh
# Stage 1: Read-only inventory (zero sysfs writes)
python3 -m deck.lab.usb_gadget_probe

# Inspect /data/adb/edge-core/usb_gadget_lab_report.json and confirm:
# - Live attributes and full f_* directory list under /sys/class/android_usb/android0/
# - diag_active == false

# Stage 2: Opt-in bounded composite probe (30s default, 120s max)
DECK_LAB_USB_GADGET_PROBE=1 python3 -m deck.lab.usb_gadget_probe \
  --profile rndis,adb,acm --duration 30
```

### Option B: From Android root shell (when chroot `/sys` is not bind-mounted)

```sh
# Stage 1: Read-only inventory from Android root shell
sh /path/to/ghost-deck/deck/lab/usb_gadget_probe/android_probe.sh

# Stage 2: Opt-in bounded composite probe with trap-based rollback
DECK_LAB_USB_GADGET_PROBE=1 sh /path/to/ghost-deck/deck/lab/usb_gadget_probe/android_probe.sh \
  --profile rndis,adb,acm --duration 30
```

Real-signal verification checks in `/data/adb/edge-core/usb_gadget_lab_report.json`:
- Stage 1 records live attribute values and full `f_*` directory list with `stage1_writes == 0`.
- Stage 2 observes `state == "CONFIGURED"` on a connected host for at least one
  composite profile containing `adb` and `rndis`, confirms `10.77.77.2` on `rndis0`
  remains reachable, and confirms automatic baseline restoration after timer expiry.

## Graduation Criteria

Do **not** modify production `deck/rndis_keep.py`, `deck/rf_collector.py`, or
`deck/index.html` (and do **not** add `usb_gadget_probe` to `boot/stage2-service.sh`)
until all of the following pass on-device:

1. **Three consecutive** bounded composite runs complete with automatic baseline restore
   and **zero** lost ADB sessions.
2. **Zero** interference with `lte_watch.py`, `/dev/diag`, `deck_watchdog.sh`, or
   `:8400` across a **20-minute** soak window.
3. **Cold-reboot test** confirms default boot USB recovery (`mtp,adb` or `rndis,adb`)
   remains intact.

## Offline Verification

Run the offline unit test suite on any host without tablet hardware:

```sh
pytest tests/test_lab_usb_gadget_probe.py -v
```
