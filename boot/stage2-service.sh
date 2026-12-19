#!/system/bin/sh
# Stage2 boot hook: wait for chroot deck, evict factory diag holder, start lte_watch

EDGE_CORE_DIR="${EDGE_CORE_DIR:-/data/adb/edge-core}"
STAGE2_LOG="${STAGE2_LOG:-$EDGE_CORE_DIR/stage2-boot.log}"
STAGE2_HEALTH_FILE="${STAGE2_HEALTH_FILE:-$EDGE_CORE_DIR/stage2-health.state}"
BOOT_HEALTH_EXPECTED_UID="${BOOT_HEALTH_EXPECTED_UID:-0}"
STAGE2_LOG_MAX_BYTES="${STAGE2_LOG_MAX_BYTES:-1048576}"
STAGE2_LOG_MAX_BACKUPS="${STAGE2_LOG_MAX_BACKUPS:-3}"
CH="${CH:-/data/local/linux}"
DECK_LOG_DIR="${DECK_LOG_DIR:-$CH/root/deck/logs}"
HOST_DECK_LOG="${HOST_DECK_LOG:-$DECK_LOG_DIR/deck.log}"
STAGE2_DECK_LOG="${STAGE2_DECK_LOG:-$HOST_DECK_LOG}"
LOG_MAX_BYTES="${LOG_MAX_BYTES:-2097152}"
LOG_MAX_BACKUPS="${LOG_MAX_BACKUPS:-3}"
KMSG="${KMSG:-/dev/kmsg}"
PROC_MOUNTS="${PROC_MOUNTS:-/proc/mounts}"
DECK_BOOT_LIB="${DECK_BOOT_LIB:-/data/adb/service.d/99-deck.sh}"
WIFI_SOCKETS_SRC="${WIFI_SOCKETS_SRC:-/data/misc/wifi/sockets}"
WIFI_SOCKETS_DST="${WIFI_SOCKETS_DST:-$CH/data/misc/wifi/sockets}"
STAGE2_WAIT_MAX_ATTEMPTS="${STAGE2_WAIT_MAX_ATTEMPTS:-90}"
case "$STAGE2_WAIT_MAX_ATTEMPTS" in
  ''|*[!0-9]*) STAGE2_WAIT_MAX_ATTEMPTS=90 ;;
esac
STAGE2_WAIT_INTERVAL="${STAGE2_WAIT_INTERVAL:-2}"
case "$STAGE2_WAIT_INTERVAL" in
  ''|*[!0-9]*) STAGE2_WAIT_INTERVAL=2 ;;
esac
STAGE2_WAIT_MAX_CYCLES="${STAGE2_WAIT_MAX_CYCLES:-3}"
case "$STAGE2_WAIT_MAX_CYCLES" in
  ''|*[!0-9]*|0) STAGE2_WAIT_MAX_CYCLES=3 ;;
esac
STAGE2_RETRY_BACKOFF_INITIAL="${STAGE2_RETRY_BACKOFF_INITIAL:-15}"
case "$STAGE2_RETRY_BACKOFF_INITIAL" in
  ''|*[!0-9]*|0) STAGE2_RETRY_BACKOFF_INITIAL=15 ;;
esac
STAGE2_RETRY_BACKOFF_MAX="${STAGE2_RETRY_BACKOFF_MAX:-60}"
case "$STAGE2_RETRY_BACKOFF_MAX" in
  ''|*[!0-9]*|0) STAGE2_RETRY_BACKOFF_MAX=60 ;;
esac

stage2_kmsg_log() {
  _s2km_msg="$1"
  if [ -n "${KMSG:-}" ] && [ ! -L "$KMSG" ] && [ -w "$KMSG" ]; then
    if [ -c "$KMSG" ] || [ -f "$KMSG" ]; then
      printf '[ghost-deck] %s\n' "$_s2km_msg" >> "$KMSG" 2>/dev/null || true
    fi
  fi
  return 0
}

kmsg_log() {
  stage2_kmsg_log "$1"
}

get_size() {
  _path="$1"
  if [ ! -f "$_path" ] || [ -L "$_path" ]; then
    return 1
  fi
  _out=$(stat -c '%s' "$_path" 2>/dev/null) || _out=$(stat -f '%z' "$_path" 2>/dev/null) || _out=$(wc -c < "$_path" 2>/dev/null | tr -d '[:space:]') || return 1
  case "$_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

rotate_log() {
  _log="$1"
  _max_bytes="${2:-$LOG_MAX_BYTES}"
  _max_backups="${3:-$LOG_MAX_BACKUPS}"

  [ -n "$_log" ] || return 0
  [ ! -L "$_log" ] && [ -f "$_log" ] || return 0
  case "$_max_bytes" in
    ''|*[!0-9]*) return 0 ;;
  esac
  [ "$_max_bytes" -gt 0 ] || return 0
  case "$_max_backups" in
    ''|*[!0-9]*) _max_backups=3 ;;
  esac

  _size=$(get_size "$_log") || return 0
  if [ "$_size" -lt "$_max_bytes" ]; then
    return 0
  fi

  if [ "$_max_backups" -gt 0 ]; then
    rm -f "${_log}.${_max_backups}" 2>/dev/null
    _i=$((_max_backups - 1))
    while [ "$_i" -ge 1 ]; do
      _next=$((_i + 1))
      if [ -f "${_log}.${_i}" ] && [ ! -L "${_log}.${_i}" ]; then
        mv -f "${_log}.${_i}" "${_log}.${_next}" 2>/dev/null || true
      fi
      _i=$((_i - 1))
    done
    rm -f "${_log}.1" 2>/dev/null
    cp "${_log}" "${_log}.1" 2>/dev/null && chmod 600 "${_log}.1" 2>/dev/null || true
  fi
  : > "${_log}" 2>/dev/null || true
  return 0
}

stage2_log() {
  _s2l_msg="$1"
  stage2_kmsg_log "[STAGE2] $_s2l_msg"
  printf '%s\n' "$_s2l_msg"
}

_s2_log() {
  stage2_log "$1"
  if [ "${_s2_lib_loaded:-0}" -eq 1 ] && prepare_host_log; then
    printf '%s\n' "$1" >> "$HOST_LOG"
  fi
}

TRUST_ERR="${TRUST_ERR:-}"

_s2_get_uid() {
  _path="$1"
  _out=$(stat -c '%u' "$_path" 2>/dev/null) || _out=$(stat -f '%u' "$_path" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

_s2_get_mode() {
  _path="$1"
  _out=$(stat -c '%a' "$_path" 2>/dev/null) || _out=$(stat -f '%Lp' "$_path" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-7]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

_s2_verify_trusted_dir() {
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

  _uid=$(_s2_get_uid "$_dir") || {
    TRUST_ERR="failed to stat uid for directory $_dir"
    return 1
  }
  if [ "$_uid" != "$_expected_uid" ]; then
    TRUST_ERR="directory $_dir owned by uid $_uid (expected $_expected_uid)"
    return 1
  fi

  _mode=$(_s2_get_mode "$_dir") || {
    TRUST_ERR="failed to stat mode for directory $_dir"
    return 1
  }
  if [ $(( (0$_mode) & 0022 )) -ne 0 ]; then
    TRUST_ERR="directory $_dir has unsafe mode $_mode (group/world-writable)"
    return 1
  fi

  return 0
}

_s2_verify_dir_ancestors() {
  _s2va_dir="$1"
  _s2va_uid="${2:-0}"
  TRUST_ERR=""

  if [ -z "$_s2va_dir" ]; then
    TRUST_ERR="empty directory path"
    return 1
  fi

  _s2va_cur="$_s2va_dir"
  while [ "$_s2va_cur" != "/" ]; do
    case "$_s2va_cur" in
      */) _s2va_cur="${_s2va_cur%/}" ;;
      *) break ;;
    esac
  done
  [ -n "$_s2va_cur" ] || _s2va_cur="/"

  _s2va_nearest=""
  while :; do
    if [ -L "$_s2va_cur" ]; then
      TRUST_ERR="ancestor $_s2va_cur is a symlink"
      return 1
    fi
    if [ -z "$_s2va_nearest" ] && [ -e "$_s2va_cur" ]; then
      _s2va_nearest="$_s2va_cur"
    fi
    _s2va_parent=$(dirname "$_s2va_cur")
    if [ "$_s2va_parent" = "$_s2va_cur" ]; then
      break
    fi
    _s2va_cur="$_s2va_parent"
  done

  if [ -z "$_s2va_nearest" ]; then
    TRUST_ERR="no existing ancestor for directory $_s2va_dir"
    return 1
  fi

  _s2_verify_trusted_dir "$_s2va_nearest" "$_s2va_uid"
}

_s2_verify_rel_no_symlink() {
  _s2vr_base="$1"
  _s2vr_rel="$2"
  TRUST_ERR=""

  if [ -z "$_s2vr_base" ] || [ -z "$_s2vr_rel" ]; then
    TRUST_ERR="empty mount target path"
    return 1
  fi

  _s2vr_cur="${_s2vr_base%/}"
  _s2vr_rest="$_s2vr_rel"
  while [ -n "$_s2vr_rest" ]; do
    _s2vr_part="${_s2vr_rest%%/*}"
    case "$_s2vr_rest" in
      */*) _s2vr_rest="${_s2vr_rest#*/}" ;;
      *) _s2vr_rest="" ;;
    esac
    [ -n "$_s2vr_part" ] || continue
    _s2vr_cur="$_s2vr_cur/$_s2vr_part"
    if [ -L "$_s2vr_cur" ]; then
      TRUST_ERR="mount target component $_s2vr_cur is a symlink"
      return 1
    fi
    if [ -e "$_s2vr_cur" ] && [ ! -d "$_s2vr_cur" ]; then
      TRUST_ERR="mount target component $_s2vr_cur is not a directory"
      return 1
    fi
  done

  return 0
}

_s2_verify_trusted_file() {
  _file="$1"
  _expected_uid="${2:-0}"
  TRUST_ERR=""

  if [ -z "$_file" ]; then
    TRUST_ERR="empty file path"
    return 1
  fi

  _parent=$(dirname "$_file")
  if ! _s2_verify_trusted_dir "$_parent" "$_expected_uid"; then
    TRUST_ERR="parent $TRUST_ERR"
    return 1
  fi

  if [ -L "$_file" ]; then
    TRUST_ERR="file $_file is a symlink"
    return 1
  fi
  if [ ! -f "$_file" ]; then
    TRUST_ERR="file $_file is not a regular file"
    return 1
  fi

  _uid=$(_s2_get_uid "$_file") || {
    TRUST_ERR="failed to stat uid for file $_file"
    return 1
  }
  if [ "$_uid" != "$_expected_uid" ]; then
    TRUST_ERR="file $_file owned by uid $_uid (expected $_expected_uid)"
    return 1
  fi

  _mode=$(_s2_get_mode "$_file") || {
    TRUST_ERR="failed to stat mode for file $_file"
    return 1
  }
  if [ $(( (0$_mode) & 0022 )) -ne 0 ]; then
    TRUST_ERR="file $_file has unsafe mode $_mode (group/world-writable)"
    return 1
  fi

  return 0
}

_s2_prepare_deck_log() {
  TRUST_ERR=""
  if [ -z "$DECK_LOG_DIR" ]; then
    TRUST_ERR="empty log directory path"
    return 1
  fi
  if [ ! -e "$DECK_LOG_DIR" ] && [ ! -L "$DECK_LOG_DIR" ]; then
    _s2_log_parent=$(dirname "$DECK_LOG_DIR")
    if ! verify_trusted_dir "$_s2_log_parent" 0; then
      TRUST_ERR="log dir parent $TRUST_ERR"
      return 1
    fi
    mkdir -p "$DECK_LOG_DIR" 2>/dev/null && chmod 700 "$DECK_LOG_DIR" 2>/dev/null || true
  fi
  verify_trusted_dir "$DECK_LOG_DIR" 0 || return 1
  verify_trusted_log "$STAGE2_DECK_LOG" 0 || return 1
  return 0
}

_s2_write_health() {
  _s2h_phase="${1:-unknown}"
  _s2h_status="${2:-UNKNOWN}"
  _s2h_failures="${3:-0}"
  _s2h_reason="${4:-none}"
  _s2h_uid="${5:-${BOOT_HEALTH_EXPECTED_UID:-0}}"
  _s2h_file="${STAGE2_HEALTH_FILE:-}"

  if [ "${_s2_lib_loaded:-0}" -eq 1 ]; then
    write_boot_health "$_s2h_phase" "$_s2h_status" "$_s2h_failures" "$_s2h_reason" "$_s2h_uid" "$_s2h_file"
    return $?
  fi

  case "$_s2h_failures" in
    ''|*[!0-9]*) _s2h_failures=0 ;;
  esac

  if [ -z "$_s2h_file" ]; then
    stage2_kmsg_log "[STAGE2] REFUSED stage2_health: empty stage2 health path"
    return 1
  fi

  _s2h_dir=$(dirname "$_s2h_file")
  if ! _s2_verify_dir_ancestors "$_s2h_dir" "$_s2h_uid"; then
    stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_file): $TRUST_ERR"
    return 1
  fi
  if [ ! -e "$_s2h_dir" ] && [ ! -L "$_s2h_dir" ]; then
    (umask 077 && mkdir -p "$_s2h_dir" 2>/dev/null && chmod 700 "$_s2h_dir" 2>/dev/null) || true
  fi

  if ! _s2_verify_trusted_dir "$_s2h_dir" "$_s2h_uid"; then
    stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_file): $TRUST_ERR"
    return 1
  fi

  _s2h_tmp="${_s2h_file}.tmp.$$"
  for _s2h_f in "$_s2h_file" "$_s2h_tmp"; do
    if [ -L "$_s2h_f" ]; then
      stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_f): symlink"
      return 1
    fi
    if [ -e "$_s2h_f" ]; then
      if [ ! -f "$_s2h_f" ]; then
        stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_f): not a regular file"
        return 1
      fi
      _s2h_fuid=$(stat -c '%u' "$_s2h_f" 2>/dev/null) || _s2h_fuid=$(stat -f '%u' "$_s2h_f" 2>/dev/null) || {
        stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_f): failed to stat uid"
        return 1
      }
      case "$_s2h_fuid" in
        ''|*[!0-9]*) stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_f): invalid uid"; return 1 ;;
      esac
      if [ "$_s2h_fuid" != "$_s2h_uid" ]; then
        stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_f): uid $_s2h_fuid != $_s2h_uid"
        return 1
      fi
      _s2h_fmode=$(stat -c '%a' "$_s2h_f" 2>/dev/null) || _s2h_fmode=$(stat -f '%Lp' "$_s2h_f" 2>/dev/null) || {
        stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_f): failed to stat mode"
        return 1
      }
      case "$_s2h_fmode" in
        ''|*[!0-7]*) stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_f): invalid mode"; return 1 ;;
      esac
      if [ $(( (0$_s2h_fmode) & 0022 )) -ne 0 ]; then
        stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_f): unsafe mode $_s2h_fmode"
        return 1
      fi
    fi
  done

  _s2h_reason=$(printf '%s' "$_s2h_reason" | tr '\r\n' '  ')
  [ -n "$_s2h_reason" ] || _s2h_reason="none"
  _s2h_ts=$(date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || echo "1970-01-01T00:00:00Z")

  if ! (
    umask 077
    printf 'phase=%s\nstatus=%s\nconsecutive_failures=%s\nlast_error=%s\nupdated_utc=%s\n' \
      "$_s2h_phase" "$_s2h_status" "$_s2h_failures" "$_s2h_reason" "$_s2h_ts" > "$_s2h_tmp"
  ) 2>/dev/null; then
    rm -f "$_s2h_tmp" 2>/dev/null || true
    stage2_kmsg_log "[STAGE2] ERROR failed to write stage2_health temp $_s2h_tmp"
    return 1
  fi

  chmod 600 "$_s2h_tmp" 2>/dev/null || true
  if ! mv -f "$_s2h_tmp" "$_s2h_file" 2>/dev/null; then
    rm -f "$_s2h_tmp" 2>/dev/null || true
    stage2_kmsg_log "[STAGE2] ERROR failed to rename stage2_health temp $_s2h_tmp -> $_s2h_file"
    return 1
  fi

  sync 2>/dev/null || true
  return 0
}

_s2_launch_py() {
  _lp_name="$1"
  _lp_rel="$2"
  _lp_echo_pid="${3:-1}"
  if ! verify_trusted_script "$CH$_lp_rel" 0; then
    _s2_log "[STAGE2] REFUSED $_lp_name: TRUST_ERR=${TRUST_ERR:-untrusted script}"
    return 1
  fi
  if _s2_prepare_deck_log; then
    _lp_log="$STAGE2_DECK_LOG"
  else
    _s2_log "[STAGE2] WARNING: deck log untrusted (${TRUST_ERR:-untrusted log}); launching $_lp_name without log file"
    _lp_log="/dev/null"
  fi
  setsid sh -c 'chroot "$1" /bin/sh -c "export PATH=/usr/bin:/bin:/usr/sbin:/sbin; exec /usr/bin/python3 -u $2" >> "$3" 2>&1' _ "$CH" "$_lp_rel" "$_lp_log" </dev/null >/dev/null 2>&1 &
  if [ "$_lp_echo_pid" = "1" ]; then
    stage2_log "$_lp_name launched pid=$!"
  fi
  return 0
}

stage2_main() {
  if [ "${STAGE2_NO_EXEC_LOG:-0}" != "1" ]; then
    _s2_log_uid="${BOOT_HEALTH_EXPECTED_UID:-0}"
    if [ -n "${EDGE_CORE_DIR:-}" ] && [ ! -e "$EDGE_CORE_DIR" ] && [ ! -L "$EDGE_CORE_DIR" ]; then
      if _s2_verify_dir_ancestors "$EDGE_CORE_DIR" "$_s2_log_uid"; then
        (umask 077 && mkdir -p "$EDGE_CORE_DIR" 2>/dev/null && chmod 700 "$EDGE_CORE_DIR" 2>/dev/null) || true
      fi
    fi

    _s2_log_ok=0
    _s2_log_err=""
    if [ -z "${STAGE2_LOG:-}" ]; then
      _s2_log_err="empty STAGE2_LOG path"
    else
      _s2_log_dir=$(dirname "$STAGE2_LOG")
      if ! _s2_verify_dir_ancestors "$_s2_log_dir" "$_s2_log_uid"; then
        _s2_log_err="$TRUST_ERR"
      else
        if [ ! -e "$_s2_log_dir" ] && [ ! -L "$_s2_log_dir" ]; then
          (umask 077 && mkdir -p "$_s2_log_dir" 2>/dev/null && chmod 700 "$_s2_log_dir" 2>/dev/null) || true
        fi
        if ! _s2_verify_trusted_dir "$_s2_log_dir" "$_s2_log_uid"; then
          _s2_log_err="$TRUST_ERR"
        elif [ -L "$STAGE2_LOG" ]; then
          _s2_log_err="log $STAGE2_LOG is a symlink"
        elif [ -e "$STAGE2_LOG" ] && ! _s2_verify_trusted_file "$STAGE2_LOG" "$_s2_log_uid"; then
          _s2_log_err="$TRUST_ERR"
        elif ( umask 077 && : >> "$STAGE2_LOG" ) 2>/dev/null; then
          _s2_log_ok=1
        else
          _s2_log_err="unable to open $STAGE2_LOG for append"
        fi
      fi
    fi

    if [ "$_s2_log_ok" -eq 1 ]; then
      rotate_log "$STAGE2_LOG" "$STAGE2_LOG_MAX_BYTES" "$STAGE2_LOG_MAX_BACKUPS"
      exec >>"$STAGE2_LOG" 2>&1
    else
      stage2_kmsg_log "[STAGE2] WARNING: unable to prepare ${STAGE2_LOG:-<empty>} (${_s2_log_err:-untrusted}); logging to kmsg/stderr only"
      printf '[STAGE2] WARNING: unable to prepare %s (%s); logging to kmsg/stderr only\n' "${STAGE2_LOG:-<empty>}" "${_s2_log_err:-untrusted}" >&2
    fi
  fi

  stage2_log "==== stage2 service $(date -u '+%F %T') ===="
  sync 2>/dev/null || true

  _s2_lib_loaded=0
  if [ -e "$DECK_BOOT_LIB" ] || [ -L "$DECK_BOOT_LIB" ]; then
    if _s2_verify_trusted_file "$DECK_BOOT_LIB" 0 && [ -r "$DECK_BOOT_LIB" ]; then
      DECK_BOOT_LIB_ONLY=1
      # shellcheck source=./99-deck.sh
      . "$DECK_BOOT_LIB"
      _s2_lib_loaded=1
    else
      if [ -z "$TRUST_ERR" ]; then
        TRUST_ERR="file $DECK_BOOT_LIB is not readable"
      fi
      stage2_log "[STAGE2] ERROR: REFUSED boot library ($DECK_BOOT_LIB): TRUST_ERR=${TRUST_ERR}"
    fi
  fi

  _s2_ch_trusted=0
  if [ "$_s2_lib_loaded" -eq 1 ]; then
    if verify_chroot_paths "$CH" 0; then
      _s2_ch_trusted=1
    fi
  else
    if _s2_verify_trusted_dir "$CH" 0; then
      _s2_ch_trusted=1
    fi
  fi

  if [ "$_s2_ch_trusted" -eq 1 ]; then
    _s2_ch_prefix="${CH%/}/"
    case "$WIFI_SOCKETS_DST" in
      "${_s2_ch_prefix}"*)
        _s2_wifi_rel="${WIFI_SOCKETS_DST#"$_s2_ch_prefix"}"
        if ! _s2_verify_rel_no_symlink "$CH" "$_s2_wifi_rel"; then
          _s2_ch_trusted=0
        fi
        ;;
      *)
        _s2_wcur="$WIFI_SOCKETS_DST"
        while [ "$_s2_wcur" != "/" ]; do
          case "$_s2_wcur" in
            */) _s2_wcur="${_s2_wcur%/}" ;;
            *) break ;;
          esac
        done
        [ -n "$_s2_wcur" ] || _s2_wcur="/"
        if [ -e "$_s2_wcur" ] && [ ! -d "$_s2_wcur" ]; then
          _s2_ch_trusted=0
          TRUST_ERR="wifi sockets target $WIFI_SOCKETS_DST is not a directory"
        else
          while :; do
            if [ -L "$_s2_wcur" ]; then
              _s2_ch_trusted=0
              TRUST_ERR="wifi sockets target component $_s2_wcur is a symlink"
              break
            fi
            _s2_wpar=$(dirname "$_s2_wcur")
            if [ "$_s2_wpar" = "$_s2_wcur" ]; then
              break
            fi
            _s2_wcur="$_s2_wpar"
          done
        fi
        ;;
    esac
  fi

  if [ "$_s2_ch_trusted" -ne 1 ]; then
    stage2_log "[STAGE2] ERROR: REFUSED wifi sockets mount: TRUST_ERR=${TRUST_ERR:-untrusted chroot}"
  else
    _s2_mkdir_err=$(mkdir -p "$WIFI_SOCKETS_DST" 2>&1)
    _s2_mkdir_rc=$?
    if [ "$_s2_mkdir_rc" -ne 0 ]; then
      _s2_mkdir_err=$(printf '%s' "$_s2_mkdir_err" | tr '\r\n' '  ')
      stage2_log "[STAGE2] WARN: failed to create $WIFI_SOCKETS_DST (rc=$_s2_mkdir_rc: ${_s2_mkdir_err:-no stderr})"
    elif [ "$_s2_lib_loaded" -eq 1 ]; then
      if ! mount_with_retry "$WIFI_SOCKETS_DST" optional -o bind "$WIFI_SOCKETS_SRC" "$WIFI_SOCKETS_DST"; then
        stage2_log "[STAGE2] WARN: wifi sockets bind mount degraded: ${MOUNT_ERR:-unknown error}"
      fi
    else
      _s2_mounts="${PROC_MOUNTS:-/proc/mounts}"
      _s2_mounted=0
      if [ -r "$_s2_mounts" ]; then
        _s2_mnt=""
        while IFS=' 	' read -r _s2_src _s2_mnt _s2_rest || [ -n "${_s2_mnt:-}" ]; do
          if [ "${_s2_mnt:-}" = "$WIFI_SOCKETS_DST" ]; then
            _s2_mounted=1
            break
          fi
          _s2_mnt=""
        done < "$_s2_mounts"
      fi
      if [ "$_s2_mounted" -eq 0 ]; then
        _s2_err=$(mount -o bind "$WIFI_SOCKETS_SRC" "$WIFI_SOCKETS_DST" 2>&1)
        _s2_rc=$?
        if [ "$_s2_rc" -ne 0 ]; then
          _s2_err=$(printf '%s' "$_s2_err" | tr '\r\n' '  ')
          stage2_log "[STAGE2] WARN: wifi sockets bind mount failed (rc=$_s2_rc: ${_s2_err:-no stderr})"
        else
          _s2_mounted=0
          if [ -r "$_s2_mounts" ]; then
            _s2_mnt=""
            while IFS=' 	' read -r _s2_src _s2_mnt _s2_rest || [ -n "${_s2_mnt:-}" ]; do
              if [ "${_s2_mnt:-}" = "$WIFI_SOCKETS_DST" ]; then
                _s2_mounted=1
                break
              fi
              _s2_mnt=""
            done < "$_s2_mounts"
          fi
          if [ "$_s2_mounted" -eq 0 ]; then
            stage2_log "[STAGE2] WARN: wifi sockets bind mount exited 0 but $WIFI_SOCKETS_DST not found in $_s2_mounts"
          fi
        fi
      fi
    fi
  fi

  if [ "${STAGE2_MOUNT_ONLY:-0}" = "1" ]; then
    if [ "$_s2_ch_trusted" -ne 1 ]; then
      return 1
    fi
    return 0
  fi

  _s2_ready=0
  _s2_cycle=1
  _s2_backoff="$STAGE2_RETRY_BACKOFF_INITIAL"
  if [ "$_s2_backoff" -gt "$STAGE2_RETRY_BACKOFF_MAX" ]; then
    _s2_backoff="$STAGE2_RETRY_BACKOFF_MAX"
  fi

  while [ "$_s2_cycle" -le "$STAGE2_WAIT_MAX_CYCLES" ]; do
    _s2_i=0
    while [ "$_s2_i" -lt "$STAGE2_WAIT_MAX_ATTEMPTS" ]; do
      if netstat -tln 2>/dev/null | grep -q ':8400 '; then
        _s2_ready=1
        break
      fi
      sleep "$STAGE2_WAIT_INTERVAL"
      _s2_i=$((_s2_i + 1))
    done
    if [ "$_s2_ready" -ne 1 ] && netstat -tln 2>/dev/null | grep -q ':8400 '; then
      _s2_ready=1
    fi
    if [ "$_s2_ready" -eq 1 ]; then
      break
    fi

    if [ "$_s2_cycle" -lt "$STAGE2_WAIT_MAX_CYCLES" ]; then
      _s2_log "[STAGE2] WARN: timed out waiting for :8400 (cycle $_s2_cycle/$STAGE2_WAIT_MAX_CYCLES, $STAGE2_WAIT_MAX_ATTEMPTS attempts); retrying in ${_s2_backoff}s"
      _s2_write_health "stage2_wait_8400" "RETRYING" "$_s2_cycle" "timed out waiting for :8400 (cycle $_s2_cycle/$STAGE2_WAIT_MAX_CYCLES)" || true
      sleep "$_s2_backoff"
      _s2_backoff=$((_s2_backoff * 2))
      if [ "$_s2_backoff" -gt "$STAGE2_RETRY_BACKOFF_MAX" ]; then
        _s2_backoff="$STAGE2_RETRY_BACKOFF_MAX"
      fi
    fi
    _s2_cycle=$((_s2_cycle + 1))
  done

  if [ "$_s2_ready" -ne 1 ]; then
    _s2_timeout_err="timed out waiting for :8400 after $STAGE2_WAIT_MAX_CYCLES cycle(s) x $STAGE2_WAIT_MAX_ATTEMPTS attempts (${STAGE2_WAIT_INTERVAL}s interval)"
    _s2_log "[STAGE2] ERROR: $_s2_timeout_err; refusing chroot launches"
    _s2_write_health "stage2_wait_8400" "DEGRADED" "$STAGE2_WAIT_MAX_CYCLES" "$_s2_timeout_err" || true
    return 1
  fi

  if [ "$_s2_lib_loaded" -ne 1 ]; then
    _s2_log "[STAGE2] ERROR: boot library unavailable ($DECK_BOOT_LIB); refusing chroot launches"
    _s2_write_health "stage2_lib" "DEGRADED" 1 "boot library unavailable ($DECK_BOOT_LIB)" || true
    return 1
  fi

  if ! verify_chroot_paths "$CH" 0; then
    _s2_log "[STAGE2] ERROR: REFUSED chroot launch: TRUST_ERR=${TRUST_ERR:-untrusted chroot}"
    _s2_write_health "stage2_trust" "DEGRADED" 1 "REFUSED chroot launch: ${TRUST_ERR:-untrusted chroot}" || true
    return 1
  fi

  for _s2_req_mnt in "$CH/proc" "$CH/dev" "$CH/dev/pts"; do
    if ! is_mounted "$_s2_req_mnt"; then
      _s2_log "[STAGE2] ERROR: REFUSED chroot launch: required mount missing: $_s2_req_mnt"
      _s2_write_health "stage2_mounts" "DEGRADED" 1 "required mount missing: $_s2_req_mnt" || true
      return 1
    fi
  done

  if _s2_prepare_deck_log; then
    rotate_log "$STAGE2_DECK_LOG" "$LOG_MAX_BYTES" "$LOG_MAX_BACKUPS"
  else
    _s2_log "[STAGE2] WARNING: deck log untrusted (${TRUST_ERR:-untrusted log}); skipping rotation"
  fi

  _s2_refused_count=0
  _s2_refused_targets=""

  pkill -f hq_ftm 2>/dev/null
  if ! pgrep -f lte_watch.py >/dev/null; then
    if ! _s2_launch_py "lte_watch" "/root/deck/lte/lte_watch.py" 1; then
      _s2_refused_count=$((_s2_refused_count + 1))
      _s2_refused_targets="${_s2_refused_targets:+$_s2_refused_targets,}lte_watch"
    fi
  else
    stage2_log "lte_watch already up"
  fi
  if ! pgrep -f rf_collector >/dev/null; then
    if ! _s2_launch_py "rf_collector" "/root/deck/rf_collector.py" 1; then
      _s2_refused_count=$((_s2_refused_count + 1))
      _s2_refused_targets="${_s2_refused_targets:+$_s2_refused_targets,}rf_collector"
    fi
  fi
  if ! pgrep -f rf_watchdog >/dev/null; then
    if ! _s2_launch_py "rf_watchdog" "/root/deck/rf_watchdog.py" 1; then
      _s2_refused_count=$((_s2_refused_count + 1))
      _s2_refused_targets="${_s2_refused_targets:+$_s2_refused_targets,}rf_watchdog"
    fi
  fi
  if ! pgrep -f usb_pull >/dev/null; then
    if ! _s2_launch_py "usb_pull" "/root/deck/usb_pull.py" 1; then
      _s2_refused_count=$((_s2_refused_count + 1))
      _s2_refused_targets="${_s2_refused_targets:+$_s2_refused_targets,}usb_pull"
    fi
  fi
  if ! pgrep -f lte_decode >/dev/null; then
    if ! _s2_launch_py "lte_decode" "/root/deck/lte_decode.py" 1; then
      _s2_refused_count=$((_s2_refused_count + 1))
      _s2_refused_targets="${_s2_refused_targets:+$_s2_refused_targets,}lte_decode"
    fi
  fi

  # deck_supervisor.py is launched and supervised solely by boot/99-deck.sh.

  if verify_trusted_script "$CH/root/deck/launch_keep.sh" 0; then
    chroot "$CH" /bin/sh -c 'export PATH=/usr/bin:/bin:/usr/sbin:/sbin; exec /bin/sh /root/deck/launch_keep.sh'
  else
    _s2_log "[STAGE2] REFUSED launch_keep.sh: TRUST_ERR=${TRUST_ERR:-untrusted script}"
    _s2_refused_count=$((_s2_refused_count + 1))
    _s2_refused_targets="${_s2_refused_targets:+$_s2_refused_targets,}launch_keep.sh"
  fi
  pgrep -f com.local.deckkiosk >/dev/null 2>&1 || am start -n com.local.deckkiosk/.MainActivity
  if [ "$_s2_refused_count" -gt 0 ]; then
    _s2_write_health "stage2_daemons" "DEGRADED" "$_s2_refused_count" "REFUSED stage2 daemons: $_s2_refused_targets" || true
    stage2_log "stage2 service complete (degraded: refused=$_s2_refused_count targets=$_s2_refused_targets)"
  else
    _s2_write_health "stage2_complete" "HEALTHY" 0 "none" || true
    stage2_log "stage2 service complete"
  fi
  sync 2>/dev/null || true
}

if [ "${DECK_STAGE2_LIB_ONLY:-0}" != "1" ]; then
  stage2_main
fi
