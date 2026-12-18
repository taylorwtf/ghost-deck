#!/system/bin/sh
# 99-deck.sh - Magisk service.d boot hook: prepare chroot mounts, then supervise deck watchdog.

CH="${CH:-/data/local/linux}"
DECK_DIR="$CH/root/deck"
LOG_DIR="$DECK_DIR/logs"
HOST_LOG="$LOG_DIR/deck.log"
CHROOT_LOG="/root/deck/logs/deck.log"
PROC_MOUNTS="${PROC_MOUNTS:-/proc/mounts}"
DECK_LOOP_SLEEP="${DECK_LOOP_SLEEP:-20}"
DECK_MAX_LOOPS="${DECK_MAX_LOOPS:-0}"
TRUST_ERR=""
MOUNT_ERR=""

# Portable stat helpers supporting Toybox, BusyBox, GNU coreutils (-c) and BSD (-f).
# Uses lstat semantics (does not follow symlinks). Fails closed on unexpected output.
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

verify_trusted_script() {
  _script="$1"
  _expected_uid="${2:-0}"
  TRUST_ERR=""

  if [ -z "$_script" ]; then
    TRUST_ERR="empty script path"
    return 1
  fi

  _parent=$(dirname "$_script")
  if ! verify_trusted_dir "$_parent" "$_expected_uid"; then
    TRUST_ERR="parent $TRUST_ERR"
    return 1
  fi

  if [ -L "$_script" ]; then
    TRUST_ERR="script $_script is a symlink"
    return 1
  fi
  if [ ! -f "$_script" ]; then
    TRUST_ERR="script $_script is not a regular file"
    return 1
  fi

  _uid=$(get_uid "$_script") || {
    TRUST_ERR="failed to stat uid for script $_script"
    return 1
  }
  if [ "$_uid" != "$_expected_uid" ]; then
    TRUST_ERR="script $_script owned by uid $_uid (expected $_expected_uid)"
    return 1
  fi

  _mode=$(get_mode "$_script") || {
    TRUST_ERR="failed to stat mode for script $_script"
    return 1
  }
  if [ $(( (0$_mode) & 0022 )) -ne 0 ]; then
    TRUST_ERR="script $_script has unsafe mode $_mode (group/world-writable)"
    return 1
  fi

  return 0
}

verify_trusted_log() {
  _log="$1"
  _expected_uid="${2:-0}"
  TRUST_ERR=""

  if [ -z "$_log" ]; then
    TRUST_ERR="empty log path"
    return 1
  fi

  _parent=$(dirname "$_log")
  if ! verify_trusted_dir "$_parent" "$_expected_uid"; then
    TRUST_ERR="log parent $TRUST_ERR"
    return 1
  fi

  if [ -L "$_log" ]; then
    TRUST_ERR="log $_log is a symlink"
    return 1
  fi

  if [ -e "$_log" ]; then
    if [ ! -f "$_log" ]; then
      TRUST_ERR="log $_log is not a regular file"
      return 1
    fi
    _uid=$(get_uid "$_log") || {
      TRUST_ERR="failed to stat uid for log $_log"
      return 1
    }
    if [ "$_uid" != "$_expected_uid" ]; then
      TRUST_ERR="log $_log owned by uid $_uid (expected $_expected_uid)"
      return 1
    fi
    _mode=$(get_mode "$_log") || {
      TRUST_ERR="failed to stat mode for log $_log"
      return 1
    }
    if [ $(( (0$_mode) & 0022 )) -ne 0 ]; then
      TRUST_ERR="log $_log has unsafe mode $_mode (group/world-writable)"
      return 1
    fi
  fi

  return 0
}

# Verify $CH and $CH/root/deck are real root-owned directories before calling chroot.
verify_chroot_paths() {
  _ch="${1:-$CH}"
  _expected_uid="${2:-0}"
  verify_trusted_dir "$_ch" "$_expected_uid" || return 1
  verify_trusted_dir "$_ch/root/deck" "$_expected_uid" || return 1
  return 0
}

prepare_host_log() {
  verify_chroot_paths "$CH" 0 || return 1
  if [ ! -e "$LOG_DIR" ] && [ ! -L "$LOG_DIR" ]; then
    mkdir -p "$LOG_DIR" 2>/dev/null && chmod 700 "$LOG_DIR" 2>/dev/null
  fi
  verify_trusted_dir "$LOG_DIR" 0 || return 1
  verify_trusted_log "$HOST_LOG" 0
}

boot_log() {
  _msg="$1"
  if prepare_host_log; then
    printf '%s\n' "$_msg" >> "$HOST_LOG"
  else
    printf '%s\n' "$_msg" >&2
  fi
}

# Exact /proc/mounts mount-point matcher (field 2 equality, no substring matches).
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

# Verify mount target directory trust (non-symlink, safe mode, expected uid) and
# optionally create missing directories while rejecting symlinked/unsafe ancestors.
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

# Verify target trust, mount if absent, capture stderr/rc, and confirm in /proc/mounts.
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

# Read-only gate: verify chroot paths, mount target trust, and all four required mounts.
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

# --- prepare chroot kernel interfaces (idempotent, fail-closed) ---
prep() {
  _prep_uid="${1:-0}"
  MOUNT_ERR=""
  TRUST_ERR=""

  if ! verify_trusted_dir "$CH" "$_prep_uid"; then
    MOUNT_ERR="$TRUST_ERR"
    return 1
  fi

  ensure_mount "$CH/proc" "$_prep_uid" -t proc proc "$CH/proc" || return 1
  ensure_mount "$CH/dev" "$_prep_uid" -o bind /dev "$CH/dev" || return 1
  ensure_mount "$CH/dev/pts" "$_prep_uid" -t devpts devpts "$CH/dev/pts" || return 1
  ensure_mount "$CH/data/misc/wifi/sockets" "$_prep_uid" -o bind /data/misc/wifi/sockets "$CH/data/misc/wifi/sockets" || return 1

  return 0
}

main_loop() {
  echo 1000000 > /sys/class/power_supply/usb/input_current_max 2>/dev/null
  export PATH=/system/bin:$PATH

  if ! prep; then
    boot_log "[BOOT] REFUSED prep: ${MOUNT_ERR:-$TRUST_ERR}"
  fi

  _loop_count=0
  # --- supervise the deck watchdog ---
  while true; do
    _loop_count=$((_loop_count + 1))

    if ! verify_chroot_paths "$CH" 0; then
      printf '[BOOT] REFUSED chroot: %s\n' "$TRUST_ERR" >&2
    elif ! prep; then
      boot_log "[BOOT] REFUSED chroot: ${MOUNT_ERR:-$TRUST_ERR}"
    else
      if ! pgrep -f deck_watchdog.sh >/dev/null 2>&1; then
        if verify_trusted_script "$DECK_DIR/deck_watchdog.sh" 0; then
          if prepare_host_log; then
            chroot "$CH" /bin/sh -c "export PATH=/usr/bin:/bin:/usr/sbin:/sbin; setsid /bin/sh /root/deck/deck_watchdog.sh >> $CHROOT_LOG 2>&1 </dev/null &"
          else
            chroot "$CH" /bin/sh -c 'export PATH=/usr/bin:/bin:/usr/sbin:/sbin; setsid /bin/sh /root/deck/deck_watchdog.sh >/dev/null 2>&1 </dev/null &'
          fi
          boot_log "[BOOT] deck watchdog (re)launched"
        else
          boot_log "[BOOT] REFUSED deck_watchdog.sh: $TRUST_ERR"
        fi
      fi

      # chroot sshd keepalive
      if ! pgrep -f "sshd -p 2222" >/dev/null 2>&1; then
        if prepare_host_log; then
          chroot "$CH" /usr/sbin/sshd -p 2222 2>>"$HOST_LOG"
        else
          chroot "$CH" /usr/sbin/sshd -p 2222 2>/dev/null
        fi
      fi
    fi

    if [ "${DECK_MAX_LOOPS:-0}" -gt 0 ] && [ "$_loop_count" -ge "$DECK_MAX_LOOPS" ]; then
      break
    fi

    sleep "$DECK_LOOP_SLEEP"
  done
}

if [ "${DECK_BOOT_LIB_ONLY:-0}" != "1" ]; then
  main_loop
fi