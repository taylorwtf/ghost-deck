#!/system/bin/sh
# Stage2 boot hook: wait for chroot deck, evict factory diag holder, start lte_watch
CH="${CH:-/data/local/linux}"
PROC_MOUNTS="${PROC_MOUNTS:-/proc/mounts}"
STAGE2_LOG="${STAGE2_LOG:-/data/adb/edge-core/stage2-boot.log}"
STAGE2_DECK_LOG="${STAGE2_DECK_LOG:-/data/local/deck.log}"
DECK_BOOT_LIB="${DECK_BOOT_LIB:-/data/adb/service.d/99-deck.sh}"
STAGE2_WAIT_MAX="${STAGE2_WAIT_MAX:-90}"
STAGE2_WAIT_SLEEP="${STAGE2_WAIT_SLEEP:-2}"

exec >>"$STAGE2_LOG" 2>&1
echo "==== stage2 service $(date -u '+%F %T') ===="

if [ -f "$DECK_BOOT_LIB" ] && [ ! -L "$DECK_BOOT_LIB" ] && [ -r "$DECK_BOOT_LIB" ]; then
  DECK_BOOT_LIB_ONLY=1
  # shellcheck source=./99-deck.sh
  . "$DECK_BOOT_LIB"
else
  TRUST_ERR=""
  MOUNT_ERR=""

  get_uid() {
    _path="$1"
    _out=$(stat -c '%u' "$_path" 2>/dev/null) || _out=$(stat -f '%u' "$_path" 2>/dev/null) || return 1
    case "$_out" in
      ''|*[!0-9]*) return 1 ;;
    esac
    printf '%s\n' "$_out"
  }

  get_mode() {
    _path="$1"
    _out=$(stat -c '%a' "$_path" 2>/dev/null) || _out=$(stat -f '%Lp' "$_path" 2>/dev/null) || return 1
    case "$_out" in
      ''|*[!0-7]*) return 1 ;;
    esac
    printf '%s\n' "$_out"
  }

  verify_trusted_dir() {
    _dir="$1"
    _expected_uid="${2:-0}"
    TRUST_ERR=""
    if [ -z "$_dir" ]; then
      TRUST_ERR="empty directory path"
      return 1
    fi
    if [ -L "$_dir" ]; then
      TRUST_ERR="directory $_dir is a symlink"
      return 1
    fi
    if [ ! -d "$_dir" ]; then
      TRUST_ERR="directory $_dir does not exist"
      return 1
    fi
    _uid=$(get_uid "$_dir") || {
      TRUST_ERR="failed to stat uid for directory $_dir"
      return 1
    }
    if [ "$_uid" != "$_expected_uid" ]; then
      TRUST_ERR="directory $_dir owned by uid $_uid (expected $_expected_uid)"
      return 1
    fi
    _mode=$(get_mode "$_dir") || {
      TRUST_ERR="failed to stat mode for directory $_dir"
      return 1
    }
    if [ $(( (0$_mode) & 0022 )) -ne 0 ]; then
      TRUST_ERR="directory $_dir has unsafe mode $_mode (group/world-writable)"
      return 1
    fi
    return 0
  }

  verify_chroot_paths() {
    _ch="${1:-$CH}"
    _expected_uid="${2:-0}"
    verify_trusted_dir "$_ch" "$_expected_uid" || return 1
    verify_trusted_dir "$_ch/root/deck" "$_expected_uid" || return 1
    return 0
  }

  is_mounted() {
    _im_target="$1"
    _im_file="${2:-${PROC_MOUNTS:-/proc/mounts}}"
    [ -n "$_im_target" ] || return 1
    [ -r "$_im_file" ] || return 1
    while [ "$_im_target" != "/" ]; do
      case "$_im_target" in
        */) _im_target="${_im_target%/}" ;;
        *) break ;;
      esac
    done
    while read -r _im_dev _im_mnt _im_rest; do
      if [ "$_im_mnt" = "$_im_target" ]; then
        return 0
      fi
    done < "$_im_file"
    return 1
  }

  verify_mount_target() {
    _vmt_target="$1"
    _vmt_uid="${2:-0}"
    _vmt_create="${3:-0}"
    _vmt_root="${4:-$CH}"
    MOUNT_ERR=""
    TRUST_ERR=""

    if [ -z "$_vmt_target" ]; then
      TRUST_ERR="empty mount target path"
      MOUNT_ERR="$TRUST_ERR"
      return 1
    fi

    while [ "$_vmt_target" != "/" ]; do
      case "$_vmt_target" in
        */) _vmt_target="${_vmt_target%/}" ;;
        *) break ;;
      esac
    done
    while [ "$_vmt_root" != "/" ]; do
      case "$_vmt_root" in
        */) _vmt_root="${_vmt_root%/}" ;;
        *) break ;;
      esac
    done

    if [ -L "$_vmt_target" ]; then
      TRUST_ERR="directory $_vmt_target is a symlink"
      MOUNT_ERR="$TRUST_ERR"
      return 1
    fi

    _vmt_anc=$(dirname "$_vmt_target")
    while [ -n "$_vmt_anc" ] && [ "$_vmt_anc" != "/" ] && [ "$_vmt_anc" != "." ]; do
      if [ -L "$_vmt_anc" ]; then
        TRUST_ERR="parent directory $_vmt_anc is a symlink"
        MOUNT_ERR="$TRUST_ERR"
        return 1
      fi
      if [ -e "$_vmt_anc" ]; then
        if ! verify_trusted_dir "$_vmt_anc" "$_vmt_uid"; then
          TRUST_ERR="parent $TRUST_ERR"
          MOUNT_ERR="$TRUST_ERR"
          return 1
        fi
      fi
      if [ "$_vmt_anc" = "$_vmt_root" ]; then
        break
      fi
      _vmt_next=$(dirname "$_vmt_anc")
      [ "$_vmt_next" = "$_vmt_anc" ] && break
      _vmt_anc="$_vmt_next"
    done

    if [ ! -e "$_vmt_target" ]; then
      if [ "$_vmt_create" = "1" ]; then
        _vmt_out=$(mkdir -p "$_vmt_target" 2>&1)
        _vmt_rc=$?
        if [ "$_vmt_rc" -ne 0 ]; then
          if [ -n "$_vmt_out" ]; then
            MOUNT_ERR="mkdir -p $_vmt_target failed (rc=$_vmt_rc): $_vmt_out"
          else
            MOUNT_ERR="mkdir -p $_vmt_target failed (rc=$_vmt_rc)"
          fi
          return 1
        fi
      else
        TRUST_ERR="directory $_vmt_target does not exist"
        MOUNT_ERR="$TRUST_ERR"
        return 1
      fi
    fi

    if ! verify_trusted_dir "$_vmt_target" "$_vmt_uid"; then
      MOUNT_ERR="$TRUST_ERR"
      return 1
    fi

    return 0
  }

  ensure_mount() {
    _em_target="$1"
    _em_uid="$2"
    shift 2
    MOUNT_ERR=""
    TRUST_ERR=""

    verify_mount_target "$_em_target" "$_em_uid" 1 "$CH" || return 1

    if is_mounted "$_em_target"; then
      return 0
    fi

    _em_out=$(mount "$@" 2>&1)
    _em_rc=$?
    if [ "$_em_rc" -ne 0 ]; then
      if [ -n "$_em_out" ]; then
        MOUNT_ERR="mount $_em_target failed (rc=$_em_rc): $_em_out"
      else
        MOUNT_ERR="mount $_em_target failed (rc=$_em_rc)"
      fi
      return 1
    fi

    if ! is_mounted "$_em_target"; then
      MOUNT_ERR="mount $_em_target exited 0 but is not listed in ${PROC_MOUNTS:-/proc/mounts}"
      return 1
    fi

    return 0
  }

  verify_chroot_mounts() {
    _vcm_ch="${1:-$CH}"
    _vcm_uid="${2:-0}"
    MOUNT_ERR=""
    TRUST_ERR=""

    if ! verify_chroot_paths "$_vcm_ch" "$_vcm_uid"; then
      MOUNT_ERR="$TRUST_ERR"
      return 1
    fi

    for _vcm_rel in proc dev dev/pts data/misc/wifi/sockets; do
      _vcm_target="$_vcm_ch/$_vcm_rel"
      if ! verify_mount_target "$_vcm_target" "$_vcm_uid" 0 "$_vcm_ch"; then
        return 1
      fi
      if ! is_mounted "$_vcm_target"; then
        MOUNT_ERR="required mount $_vcm_target is not mounted in ${PROC_MOUNTS:-/proc/mounts}"
        return 1
      fi
    done

    return 0
  }
fi

if ! verify_trusted_dir "$CH" 0; then
  echo "[STAGE2] REFUSED chroot: $TRUST_ERR"
  exit 1
fi

if ! ensure_mount "$CH/data/misc/wifi/sockets" 0 -o bind /data/misc/wifi/sockets "$CH/data/misc/wifi/sockets"; then
  echo "[STAGE2] REFUSED mount $CH/data/misc/wifi/sockets: ${MOUNT_ERR:-$TRUST_ERR}"
  if [ -n "$TRUST_ERR" ]; then
    exit 1
  fi
fi

i=0; while [ "$i" -lt "$STAGE2_WAIT_MAX" ] && ! netstat -tln 2>/dev/null | grep -q ':8400 '; do sleep "$STAGE2_WAIT_SLEEP"; i=$((i+1)); done

if ! verify_chroot_mounts "$CH" 0; then
  echo "[STAGE2] REFUSED chroot launches: ${MOUNT_ERR:-$TRUST_ERR}"
  exit 1
fi

pkill -f hq_ftm 2>/dev/null
if ! netstat -tln 2>/dev/null | grep -q ':9999 '; then
  setsid sh -c 'chroot "$1" /usr/bin/python3 -u /root/deck/lte/lte_watch.py >> "$2" 2>&1' _ "$CH" "$STAGE2_DECK_LOG" </dev/null >/dev/null 2>&1 &
  echo "lte_watch launched pid=$!"
else
  echo "lte_watch already up (9999 listening)"
fi
pgrep -f rf_collector >/dev/null || {
  setsid sh -c 'chroot "$1" /usr/bin/python3 -u /root/deck/rf_collector.py >> "$2" 2>&1' _ "$CH" "$STAGE2_DECK_LOG" </dev/null >/dev/null 2>&1 &
  echo "rf_collector launched pid=$!"
}
pgrep -f rf_watchdog >/dev/null || {
  setsid sh -c 'chroot "$1" /usr/bin/python3 -u /root/deck/rf_watchdog.py >> "$2" 2>&1' _ "$CH" "$STAGE2_DECK_LOG" </dev/null >/dev/null 2>&1 &
  echo "rf_watchdog launched pid=$!"
}
pgrep -f usb_pull >/dev/null || {
  setsid sh -c 'chroot "$1" /usr/bin/python3 -u /root/deck/usb_pull.py >> "$2" 2>&1' _ "$CH" "$STAGE2_DECK_LOG" </dev/null >/dev/null 2>&1 &
  echo "usb_pull launched pid=$!"
}

pgrep -f lte_decode >/dev/null || {
  setsid sh -c 'chroot "$1" /usr/bin/python3 -u /root/deck/lte_decode.py >> "$2" 2>&1' _ "$CH" "$STAGE2_DECK_LOG" </dev/null >/dev/null 2>&1 &
  echo "lte_decode launched pid=$!"
}

setsid sh -c 'chroot "$1" /usr/bin/python3 -u /root/deck/deck_supervisor.py >> "$2" 2>&1' _ "$CH" "$STAGE2_DECK_LOG" </dev/null >/dev/null 2>&1 &

chroot "$CH" sh /root/deck/launch_keep.sh
pgrep -f com.local.deckkiosk >/dev/null 2>&1 || am start -n com.local.deckkiosk/.MainActivity
