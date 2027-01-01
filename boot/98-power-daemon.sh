#!/system/bin/sh
# 98-power-daemon.sh - Android host-side Magisk service.d launcher for power_profile.
#
# Runs strictly in the Android host namespace (outside the Linux chroot) with
# direct access to host /sys, so boot/99-deck.sh chroot mounts remain untouched.
# Shares only read-only state artifacts under /data/local/lab/power_profile/:
#   - capability_manifest.json  (Stage 1 host sysfs probe)
#   - profile_status.json       (active power profile status)
#   - guard.state               (<token> <capacity> <unix_ts> for deck_server.py)
#   - guard_status.json         (structured JSON battery guard status)
#
# Guardrails:
#   - Requires explicit opt-in DECK_LAB_POWER_PROFILE=1 (or trusted config file).
#   - Refuses symlinks on state directory, output files, and sysfs writes.
#   - Fails closed: traps EXIT/INT/TERM/HUP to restore paused PMIC charging state.
#   - Dual runtime: invokes host/chroot Python from host namespace when available,
#     or falls back to a self-contained POSIX shell probe + battery guard.

CH="${CH:-/data/local/linux}"
DECK_ROOT="${DECK_ROOT:-$CH/root}"
SYS_ROOT="${SYS_ROOT:-/sys}"
PROC_ROOT="${PROC_ROOT:-/proc}"
STATE_DIR="${POWER_PROFILE_STATE_DIR:-/data/local/lab/power_profile}"
GUARD_STATE_PATH="${POWER_GUARD_STATE_PATH:-$STATE_DIR/guard.state}"
POWER_DAEMON_LOG="${POWER_DAEMON_LOG:-$STATE_DIR/host_daemon.log}"
POWER_DAEMON_CONF="${POWER_DAEMON_CONF:-/data/adb/edge-core/power_daemon.conf}"
POWER_DAEMON_MODE="${POWER_DAEMON_MODE:-auto}"
POWER_DAEMON_ONCE="${POWER_DAEMON_ONCE:-0}"
POWER_DAEMON_PROBE_ONLY="${POWER_DAEMON_PROBE_ONLY:-0}"
POWER_DAEMON_SKIP_BOOT_WAIT="${POWER_DAEMON_SKIP_BOOT_WAIT:-0}"
POWER_GUARD_LOW_PCT="${POWER_GUARD_LOW_PCT:-40}"
POWER_GUARD_HIGH_PCT="${POWER_GUARD_HIGH_PCT:-80}"
POWER_GUARD_INTERVAL="${POWER_GUARD_INTERVAL:-30}"
HOST_PYTHON="${HOST_PYTHON:-}"

PD_PMIC_MUTATED=0
PD_RESTORE_ON_EXIT=0
PD_STOP_REQUESTED=0
PD_CHILD_PID=""
PD_PMIC_KEY=""
PD_PMIC_PATH=""
PD_PMIC_PAUSE_VAL=""
PD_PMIC_CHARGE_VAL=""
PD_LAST_CAP="0"
PD_ERR=""

pd_utc_iso() {
  date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || printf '1970-01-01T00:00:00Z'
}

pd_unix_ts() {
  _ts=$(date +%s 2>/dev/null) || _ts="1"
  case "$_ts" in
    ''|*[!0-9]*) _ts="1" ;;
  esac
  printf '%s' "$_ts"
}

pd_json_escape() {
  printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g' | tr -d '\r\n'
}

pd_log() {
  _msg="$1"
  _ts=$(pd_utc_iso)
  if [ -n "${POWER_DAEMON_LOG:-}" ] && [ ! -L "$POWER_DAEMON_LOG" ]; then
    _log_dir=$(dirname "$POWER_DAEMON_LOG")
    if [ -d "$_log_dir" ] && [ ! -L "$_log_dir" ]; then
      printf '[%s] [power-daemon] %s\n' "$_ts" "$_msg" >> "$POWER_DAEMON_LOG" 2>/dev/null || true
    fi
  fi
}

pd_ensure_state_dir() {
  _dir="$1"
  PD_ERR=""
  if [ -z "$_dir" ]; then
    PD_ERR="empty state directory"
    return 1
  fi
  if [ -L "$_dir" ]; then
    PD_ERR="refusing symlink state directory: $_dir"
    return 1
  fi
  if [ ! -d "$_dir" ]; then
    mkdir -p "$_dir" 2>/dev/null || {
      PD_ERR="failed to create state directory: $_dir"
      return 1
    }
  fi
  chmod 755 "$_dir" 2>/dev/null || true
  return 0
}

pd_atomic_write() {
  _target="$1"
  _content="$2"
  PD_ERR=""
  if [ -z "$_target" ]; then
    PD_ERR="empty target path"
    return 1
  fi
  if [ -L "$_target" ]; then
    PD_ERR="refusing to write symlink target: $_target"
    return 1
  fi
  _parent=$(dirname "$_target")
  if [ -L "$_parent" ]; then
    PD_ERR="refusing symlink parent directory: $_parent"
    return 1
  fi
  if [ ! -d "$_parent" ]; then
    mkdir -p "$_parent" 2>/dev/null || {
      PD_ERR="failed to create parent dir: $_parent"
      return 1
    }
  fi
  _tmp="${_target}.tmp.$$"
  rm -f "$_tmp" 2>/dev/null || true
  if [ -L "$_tmp" ]; then
    PD_ERR="refusing symlink temp path: $_tmp"
    return 1
  fi
  printf '%s' "$_content" > "$_tmp" 2>/dev/null || {
    rm -f "$_tmp" 2>/dev/null || true
    PD_ERR="failed to write temp file: $_tmp"
    return 1
  }
  chmod 644 "$_tmp" 2>/dev/null || true
  mv -f "$_tmp" "$_target" 2>/dev/null || {
    rm -f "$_tmp" 2>/dev/null || true
    PD_ERR="failed to atomically replace: $_target"
    return 1
  }
  return 0
}

pd_safe_sysfs_read() {
  _path="$1"
  if [ ! -f "$_path" ] || [ -L "$_path" ] || [ ! -r "$_path" ]; then
    return 1
  fi
  _val=""
  IFS= read -r _val < "$_path" 2>/dev/null || [ -n "$_val" ] || return 1
  printf '%s' "$_val" | tr -d '\r\n'
}

pd_safe_sysfs_write() {
  _path="$1"
  _val="$2"
  PD_ERR=""
  if [ -L "$_path" ]; then
    PD_ERR="refusing to write symlink sysfs node: $_path"
    return 1
  fi
  if [ ! -f "$_path" ]; then
    PD_ERR="refusing to write missing or non-regular sysfs node: $_path"
    return 1
  fi
  if ! printf '%s' "$_val" > "$_path" 2>/dev/null; then
    PD_ERR="failed to write '$_val' to $_path"
    return 1
  fi
  return 0
}

pd_node_mode_octal() {
  _p="$1"
  _m=$(stat -c '%a' "$_p" 2>/dev/null) || _m=$(stat -f '%Lp' "$_p" 2>/dev/null) || return 1
  case "$_m" in
    ''|*[!0-7]*) return 1 ;;
  esac
  printf '%s' "$_m"
}

pd_mode_has_write_bit() {
  _m="$1"
  case "$_m" in
    *[2367]|*[2367]?|*[2367]??) return 0 ;;
    *) return 1 ;;
  esac
}

pd_is_node_write_eligible() {
  _p="$1"
  if [ ! -f "$_p" ] || [ -L "$_p" ]; then
    return 1
  fi
  if [ ! -w "$_p" ]; then
    return 1
  fi
  _m=$(pd_node_mode_octal "$_p") || return 1
  pd_mode_has_write_bit "$_m"
}

pd_load_opt_in_config() {
  if [ "${DECK_LAB_POWER_PROFILE:-}" = "1" ]; then
    return 0
  fi
  if [ -n "${POWER_DAEMON_CONF:-}" ] && [ -f "$POWER_DAEMON_CONF" ] && [ ! -L "$POWER_DAEMON_CONF" ]; then
    _conf_mode=$(pd_node_mode_octal "$POWER_DAEMON_CONF" 2>/dev/null) || _conf_mode=""
    case "$_conf_mode" in
      *[2367]?|*[2367])
        pd_log "WARN refusing group/world-writable config $POWER_DAEMON_CONF (mode=$_conf_mode)"
        return 1
        ;;
    esac
    if grep -Eq '^[[:space:]]*DECK_LAB_POWER_PROFILE=1[[:space:]]*$' "$POWER_DAEMON_CONF" 2>/dev/null; then
      DECK_LAB_POWER_PROFILE=1
      export DECK_LAB_POWER_PROFILE
      return 0
    fi
  fi
  return 1
}

pd_write_guard_state_files() {
  _status="$1"
  _mode="$2"
  _cap="$3"
  _pmic="$4"
  _reason="$5"
  _ts=$(pd_unix_ts)
  _utc=$(pd_utc_iso)
  case "$_cap" in
    ''|*[!0-9]*) _cap_num="0"; _cap_json="null" ;;
    *) _cap_num="$_cap"; _cap_json="$_cap" ;;
  esac
  if [ -n "$_pmic" ]; then
    _pmic_json="\"$(pd_json_escape "$_pmic")\""
  else
    _pmic_json="null"
  fi
  pd_atomic_write "$GUARD_STATE_PATH" "$(printf '%s %s %s\n' "$_mode" "$_cap_num" "$_ts")" || true
  _gjson=$(printf '{\n  "capacity_pct": %s,\n  "execution_context": "android_host",\n  "guard_state_path": "%s",\n  "mode": "%s",\n  "pid": %s,\n  "pmic_control": %s,\n  "reason": "%s",\n  "schema_version": 1,\n  "status": "%s",\n  "utc": "%s"\n}\n' \
    "$_cap_json" \
    "$(pd_json_escape "$GUARD_STATE_PATH")" \
    "$(pd_json_escape "$_mode")" \
    "$$" \
    "$_pmic_json" \
    "$(pd_json_escape "$_reason")" \
    "$(pd_json_escape "$_status")" \
    "$_utc")
  pd_atomic_write "$STATE_DIR/guard_status.json" "$_gjson" || true
}

pd_write_profile_status_file() {
  _status="$1"
  _profile="$2"
  _restored="$3"
  _reason="$4"
  _utc=$(pd_utc_iso)
  if [ -n "$_profile" ]; then
    _prof_json="\"$(pd_json_escape "$_profile")\""
  else
    _prof_json="null"
  fi
  _pjson=$(printf '{\n  "active_profile": %s,\n  "baseline_restored": %s,\n  "execution_context": "android_host",\n  "pid": %s,\n  "reason": "%s",\n  "schema_version": 1,\n  "status": "%s",\n  "utc": "%s"\n}\n' \
    "$_prof_json" \
    "$_restored" \
    "$$" \
    "$(pd_json_escape "$_reason")" \
    "$(pd_json_escape "$_status")" \
    "$_utc")
  pd_atomic_write "$STATE_DIR/profile_status.json" "$_pjson" || true
}

# Fail-closed PMIC restoration: always re-enable charging on paused binary PMIC nodes
# or the active control tracked by this launcher.
pd_restore_pmic_charging() {
  _rc=0
  if [ -n "${PD_PMIC_PATH:-}" ] && [ -n "${PD_PMIC_CHARGE_VAL:-}" ] && [ "$PD_PMIC_MUTATED" -eq 1 ]; then
    if pd_safe_sysfs_write "$PD_PMIC_PATH" "$PD_PMIC_CHARGE_VAL"; then
      pd_log "restored PMIC control $PD_PMIC_KEY -> $PD_PMIC_CHARGE_VAL"
      PD_PMIC_MUTATED=0
    else
      pd_log "ERROR failed to restore $PD_PMIC_PATH: $PD_ERR"
      _rc=1
    fi
  fi

  # Also sweep known binary PMIC controls so no paused state survives abnormal child exit.
  _ce="$SYS_ROOT/class/power_supply/battery/charging_enabled"
  if pd_is_node_write_eligible "$_ce"; then
    _v=$(pd_safe_sysfs_read "$_ce" 2>/dev/null) || _v=""
    if [ "$_v" = "0" ]; then
      pd_safe_sysfs_write "$_ce" "1" || _rc=1
    fi
  fi
  _bis="$SYS_ROOT/class/power_supply/battery/input_suspend"
  if pd_is_node_write_eligible "$_bis"; then
    _v=$(pd_safe_sysfs_read "$_bis" 2>/dev/null) || _v=""
    if [ "$_v" = "1" ]; then
      pd_safe_sysfs_write "$_bis" "0" || _rc=1
    fi
  fi
  _uis="$SYS_ROOT/class/power_supply/usb/input_suspend"
  if pd_is_node_write_eligible "$_uis"; then
    _v=$(pd_safe_sysfs_read "$_uis" 2>/dev/null) || _v=""
    if [ "$_v" = "1" ]; then
      pd_safe_sysfs_write "$_uis" "0" || _rc=1
    fi
  fi
  return "$_rc"
}

pd_on_signal() {
  PD_STOP_REQUESTED=1
  if [ -n "${PD_CHILD_PID:-}" ]; then
    kill -TERM "$PD_CHILD_PID" 2>/dev/null || true
    wait "$PD_CHILD_PID" 2>/dev/null || true
    PD_CHILD_PID=""
  fi
  if [ "$PD_RESTORE_ON_EXIT" -eq 1 ]; then
    pd_restore_pmic_charging || true
    pd_write_guard_state_files "OK" "off" "$PD_LAST_CAP" "$PD_PMIC_KEY" "signal_exit"
    PD_RESTORE_ON_EXIT=0
  fi
  exit 0
}

pd_on_exit() {
  _exit_rc=$?
  if [ -n "${PD_CHILD_PID:-}" ]; then
    kill -TERM "$PD_CHILD_PID" 2>/dev/null || true
    wait "$PD_CHILD_PID" 2>/dev/null || true
    PD_CHILD_PID=""
  fi
  if [ "$PD_RESTORE_ON_EXIT" -eq 1 ]; then
    if pd_restore_pmic_charging; then
      if [ "$_exit_rc" -eq 0 ]; then
        pd_write_guard_state_files "OK" "off" "$PD_LAST_CAP" "$PD_PMIC_KEY" "clean_exit"
      else
        pd_write_guard_state_files "STANDBY" "standby" "$PD_LAST_CAP" "$PD_PMIC_KEY" "error_exit_restored"
      fi
    else
      pd_write_guard_state_files "STANDBY" "standby" "$PD_LAST_CAP" "$PD_PMIC_KEY" "restore_error"
    fi
    PD_RESTORE_ON_EXIT=0
  fi
}

pd_check_sysfs_available() {
  if [ ! -d "$SYS_ROOT" ]; then
    PD_ERR="sys_root_missing"
    return 1
  fi
  if [ ! -d "$SYS_ROOT/devices" ] && [ ! -d "$SYS_ROOT/class" ] && [ ! -d "$SYS_ROOT/block" ]; then
    PD_ERR="sysfs_unmounted_or_empty"
    return 1
  fi
  _mounts="$PROC_ROOT/mounts"
  _check_mounts=0
  if [ "$SYS_ROOT" = "/sys" ]; then
    _check_mounts=1
  elif [ "$PROC_ROOT" != "/proc" ] && [ -f "$_mounts" ]; then
    _check_mounts=1
  fi
  if [ "$_check_mounts" -eq 1 ] && [ -f "$_mounts" ]; then
    _found=0
    while IFS= read -r _line || [ -n "$_line" ]; do
      set -- $_line
      if [ "${3:-}" = "sysfs" ] && [ "${2:-}" = "$SYS_ROOT" ]; then
        _found=1
        break
      fi
    done < "$_mounts"
    if [ "$_found" -eq 0 ]; then
      PD_ERR="sysfs_not_in_proc_mounts"
      return 1
    fi
  fi
  PD_ERR="ok"
  return 0
}

# Detect a runnable Python 3 interpreter in host namespace:
# 1. Explicit HOST_PYTHON if executable.
# 2. Chroot Python binary invoked via chroot dynamic linker from host namespace.
pd_detect_python() {
  PD_PY_RUNNER=""
  PD_PY_LINKER=""
  PD_PY_LIBPATH=""
  PD_PY_HOME=""

  if [ -n "${HOST_PYTHON:-}" ] && [ -x "$HOST_PYTHON" ]; then
    if "$HOST_PYTHON" -c 'import sys' >/dev/null 2>&1; then
      PD_PY_RUNNER="$HOST_PYTHON"
      return 0
    fi
  fi

  _ch_py="$CH/usr/bin/python3"
  if [ -x "$_ch_py" ]; then
    for _ld in \
      "$CH/lib/ld-linux-aarch64.so.1" \
      "$CH/lib/aarch64-linux-gnu/ld-linux-aarch64.so.1" \
      "$CH/lib64/ld-linux-x86-64.so.2" \
      "$CH/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2"
    do
      if [ -x "$_ld" ]; then
        _lp="$CH/lib/aarch64-linux-gnu:$CH/usr/lib/aarch64-linux-gnu:$CH/lib/x86_64-linux-gnu:$CH/usr/lib/x86_64-linux-gnu:$CH/lib:$CH/usr/lib"
        if PYTHONHOME="$CH/usr" "$_ld" --library-path "$_lp" "$_ch_py" -c 'import sys' >/dev/null 2>&1; then
          PD_PY_RUNNER="$_ch_py"
          PD_PY_LINKER="$_ld"
          PD_PY_LIBPATH="$_lp"
          PD_PY_HOME="$CH/usr"
          return 0
        fi
      fi
    done
  fi
  return 1
}

pd_exec_python() {
  if [ -n "${PD_PY_LINKER:-}" ]; then
    DECK_LAB_POWER_PROFILE=1 \
    DECK_POWER_EXECUTION_CONTEXT=android_host \
    PYTHONHOME="$PD_PY_HOME" \
    PYTHONPATH="$DECK_ROOT" \
      "$PD_PY_LINKER" --library-path "$PD_PY_LIBPATH" "$PD_PY_RUNNER" "$@"
  else
    DECK_LAB_POWER_PROFILE=1 \
    DECK_POWER_EXECUTION_CONTEXT=android_host \
    PYTHONPATH="$DECK_ROOT" \
      "$PD_PY_RUNNER" "$@"
  fi
}

# Minimal POSIX shell Stage 1 host sysfs probe (fallback when Python is unavailable).
pd_shell_probe() {
  _utc=$(pd_utc_iso)
  if ! pd_check_sysfs_available; then
    _mjson=$(printf '{\n  "execution_context": "android_host",\n  "reason": "STANDBY_SYSFS_UNAVAILABLE",\n  "stage": "stage1_probe",\n  "status": "STANDBY",\n  "sysfs": {"available": false, "exists": false, "populated": false, "reason": "%s", "sys_root": "%s"},\n  "utc": "%s"\n}\n' \
      "$(pd_json_escape "$PD_ERR")" \
      "$(pd_json_escape "$SYS_ROOT")" \
      "$_utc")
    pd_atomic_write "$STATE_DIR/capability_manifest.json" "$_mjson" || return 1
    return 1
  fi

  # 1. Probe PMIC controls (battery + usb)
  _pmic_entries=""
  _writable_pmic=""
  _writable_pmic_count=0
  for _sup in battery usb; do
    for _attr in charging_enabled input_suspend constant_charge_current_max; do
      _key="${_sup}/${_attr}"
      _p="$SYS_ROOT/class/power_supply/${_sup}/${_attr}"
      _exists="false"
      _w_elig="false"
      _vstat="missing"
      _val_json="null"
      if [ -f "$_p" ] && [ ! -L "$_p" ]; then
        _exists="true"
        _raw=$(pd_safe_sysfs_read "$_p" 2>/dev/null) && _val_json="\"$(pd_json_escape "$_raw")\""
        if pd_is_node_write_eligible "$_p"; then
          _w_elig="true"
          _vstat="verified_writable"
          _writable_pmic_count=$((_writable_pmic_count + 1))
          _witem=$(printf '{"attribute": "%s", "key": "%s", "path": "%s", "supply": "%s"}' \
            "$_attr" "$_key" "$(pd_json_escape "$_p")" "$_sup")
          if [ -n "$_writable_pmic" ]; then
            _writable_pmic="${_writable_pmic}, ${_witem}"
          else
            _writable_pmic="$_witem"
          fi
        else
          _vstat="verified_readonly"
        fi
      fi
      _entry=$(printf '"%s": {"exists": %s, "path": "%s", "value": %s, "verification_status": "%s", "write_eligible": %s}' \
        "$_key" "$_exists" "$(pd_json_escape "$_p")" "$_val_json" "$_vstat" "$_w_elig")
      if [ -n "$_pmic_entries" ]; then
        _pmic_entries="${_pmic_entries}, ${_entry}"
      else
        _pmic_entries="$_entry"
      fi
    done
  done

  # 2. Probe devfreq controls
  _df_root="$SYS_ROOT/class/devfreq"
  _df_count=0
  _df_writable=""
  _df_writable_count=0
  _df_devs=""
  if [ -d "$_df_root" ]; then
    for _ddir in "$_df_root"/*; do
      [ -d "$_ddir" ] || continue
      _dname=$(basename "$_ddir")
      _df_count=$((_df_count + 1))
      _dattrs=""
      for _dattr in governor available_governors min_freq max_freq; do
        _dp="${_ddir}/${_dattr}"
        _dex="false"
        _dw="false"
        _dv="missing"
        _dval="null"
        if [ -f "$_dp" ] && [ ! -L "$_dp" ]; then
          _dex="true"
          _draw=$(pd_safe_sysfs_read "$_dp" 2>/dev/null) && _dval="\"$(pd_json_escape "$_draw")\""
          if pd_is_node_write_eligible "$_dp"; then
            _dw="true"
            _dv="verified_writable"
            _df_writable_count=$((_df_writable_count + 1))
            _dwitem=$(printf '{"attribute": "%s", "device": "%s", "path": "%s"}' \
              "$_dattr" "$(pd_json_escape "$_dname")" "$(pd_json_escape "$_dp")")
            if [ -n "$_df_writable" ]; then
              _df_writable="${_df_writable}, ${_dwitem}"
            else
              _df_writable="$_dwitem"
            fi
          else
            _dv="verified_readonly"
          fi
        fi
        _da=$(printf '"%s": {"exists": %s, "path": "%s", "value": %s, "verification_status": "%s", "write_eligible": %s}' \
          "$_dattr" "$_dex" "$(pd_json_escape "$_dp")" "$_dval" "$_dv" "$_dw")
        if [ -n "$_dattrs" ]; then
          _dattrs="${_dattrs}, ${_da}"
        else
          _dattrs="$_da"
        fi
      done
      _dobj=$(printf '"%s": {"attributes": {%s}, "path": "%s"}' \
        "$(pd_json_escape "$_dname")" "$_dattrs" "$(pd_json_escape "$_ddir")")
      if [ -n "$_df_devs" ]; then
        _df_devs="${_df_devs}, ${_dobj}"
      else
        _df_devs="$_dobj"
      fi
    done
  fi
  if [ "$_df_count" -gt 0 ]; then
    _df_present="true"
    _df_vstat="verified"
  else
    _df_present="false"
    _df_vstat="none_found"
  fi

  # 3. Probe cpufreq count
  _cpu_count=0
  for _cdir in "$SYS_ROOT"/devices/system/cpu/cpu*/cpufreq; do
    [ -d "$_cdir" ] || continue
    _cpu_count=$((_cpu_count + 1))
  done

  _bat_present="false"
  [ -d "$SYS_ROOT/class/power_supply/battery" ] && _bat_present="true"
  _usb_present="false"
  [ -d "$SYS_ROOT/class/power_supply/usb" ] && _usb_present="true"

  _mjson=$(printf '{\n  "cpufreq": {"cpu_count": %s, "present": %s},\n  "devfreq": {\n    "device_count": %s,\n    "devices": {%s},\n    "present": %s,\n    "verification_status": "%s",\n    "writable_controls": [%s]\n  },\n  "execution_context": "android_host",\n  "power_supply": {\n    "battery_present": %s,\n    "pmic_controls": {%s},\n    "usb_present": %s,\n    "writable_pmic_controls": [%s]\n  },\n  "reason": "probe_complete",\n  "schema_version": 1,\n  "stage": "stage1_probe",\n  "status": "OK",\n  "summary": {\n    "cpu_count": %s,\n    "devfreq_device_count": %s,\n    "writable_devfreq_control_count": %s,\n    "writable_pmic_control_count": %s\n  },\n  "sysfs": {"available": true, "exists": true, "populated": true, "reason": "ok", "sys_root": "%s"},\n  "utc": "%s"\n}\n' \
    "$_cpu_count" \
    "$([ "$_cpu_count" -gt 0 ] && printf 'true' || printf 'false')" \
    "$_df_count" \
    "$_df_devs" \
    "$_df_present" \
    "$_df_vstat" \
    "$_df_writable" \
    "$_bat_present" \
    "$_pmic_entries" \
    "$_usb_present" \
    "$_writable_pmic" \
    "$_cpu_count" \
    "$_df_count" \
    "$_df_writable_count" \
    "$_writable_pmic_count" \
    "$(pd_json_escape "$SYS_ROOT")" \
    "$_utc")

  pd_atomic_write "$STATE_DIR/capability_manifest.json" "$_mjson" || return 1
  pd_write_profile_status_file "OK" "" "true" "host_probe_complete"
  return 0
}

pd_shell_select_pmic() {
  PD_PMIC_KEY=""
  PD_PMIC_PATH=""
  PD_PMIC_PAUSE_VAL=""
  PD_PMIC_CHARGE_VAL=""

  _p="$SYS_ROOT/class/power_supply/battery/charging_enabled"
  if pd_is_node_write_eligible "$_p"; then
    PD_PMIC_KEY="battery/charging_enabled"
    PD_PMIC_PATH="$_p"
    PD_PMIC_PAUSE_VAL="0"
    PD_PMIC_CHARGE_VAL="1"
    return 0
  fi

  _p="$SYS_ROOT/class/power_supply/battery/input_suspend"
  if pd_is_node_write_eligible "$_p"; then
    PD_PMIC_KEY="battery/input_suspend"
    PD_PMIC_PATH="$_p"
    PD_PMIC_PAUSE_VAL="1"
    PD_PMIC_CHARGE_VAL="0"
    return 0
  fi

  _p="$SYS_ROOT/class/power_supply/usb/input_suspend"
  if pd_is_node_write_eligible "$_p"; then
    PD_PMIC_KEY="usb/input_suspend"
    PD_PMIC_PATH="$_p"
    PD_PMIC_PAUSE_VAL="1"
    PD_PMIC_CHARGE_VAL="0"
    return 0
  fi

  _p="$SYS_ROOT/class/power_supply/battery/constant_charge_current_max"
  if pd_is_node_write_eligible "$_p"; then
    _base=$(pd_safe_sysfs_read "$_p" 2>/dev/null) || _base=""
    case "$_base" in
      ''|*[!0-9]*) ;;
      *)
        if [ "$_base" -gt 0 ]; then
          PD_PMIC_KEY="battery/constant_charge_current_max"
          PD_PMIC_PATH="$_p"
          PD_PMIC_PAUSE_VAL="0"
          PD_PMIC_CHARGE_VAL="$_base"
          return 0
        fi
        ;;
    esac
  fi

  return 1
}

pd_shell_battery_guard() {
  if ! pd_check_sysfs_available; then
    pd_write_guard_state_files "STANDBY" "standby" "0" "" "STANDBY_SYSFS_UNAVAILABLE"
    return 0
  fi
  if ! pd_shell_select_pmic; then
    pd_write_guard_state_files "STANDBY" "standby" "0" "" "STANDBY_NO_WRITABLE_PMIC"
    return 0
  fi

  _cur_val=$(pd_safe_sysfs_read "$PD_PMIC_PATH" 2>/dev/null) || _cur_val=""
  if [ "$_cur_val" = "$PD_PMIC_PAUSE_VAL" ]; then
    _mode="paused"
  else
    _mode="charging"
  fi

  PD_RESTORE_ON_EXIT=1
  _cycles=0
  while [ "$PD_STOP_REQUESTED" -eq 0 ]; do
    _cap=$(pd_safe_sysfs_read "$SYS_ROOT/class/power_supply/battery/capacity" 2>/dev/null) || _cap=""
    case "$_cap" in
      ''|*[!0-9]*)
        pd_restore_pmic_charging || true
        pd_write_guard_state_files "STANDBY" "standby" "0" "$PD_PMIC_KEY" "STANDBY_UNREADABLE_TELEMETRY"
        PD_RESTORE_ON_EXIT=0
        return 1
        ;;
    esac
    if [ "$_cap" -lt 0 ] || [ "$_cap" -gt 100 ]; then
      pd_restore_pmic_charging || true
      pd_write_guard_state_files "STANDBY" "standby" "0" "$PD_PMIC_KEY" "STANDBY_UNREADABLE_TELEMETRY"
      PD_RESTORE_ON_EXIT=0
      return 1
    fi
    PD_LAST_CAP="$_cap"

    _target_mode="$_mode"
    if [ "$_cap" -ge "$POWER_GUARD_HIGH_PCT" ]; then
      _target_mode="paused"
    elif [ "$_cap" -le "$POWER_GUARD_LOW_PCT" ]; then
      _target_mode="charging"
    fi

    if [ "$_target_mode" = "paused" ]; then
      _target_val="$PD_PMIC_PAUSE_VAL"
    else
      _target_val="$PD_PMIC_CHARGE_VAL"
    fi

    if [ "$_cycles" -eq 0 ] || [ "$_target_mode" != "$_mode" ]; then
      if ! pd_safe_sysfs_write "$PD_PMIC_PATH" "$_target_val"; then
        pd_restore_pmic_charging || true
        pd_write_guard_state_files "STANDBY" "standby" "$_cap" "$PD_PMIC_KEY" "STANDBY_WRITE_ERROR"
        PD_RESTORE_ON_EXIT=0
        return 1
      fi
      PD_PMIC_MUTATED=1
      _mode="$_target_mode"
    fi

    pd_write_guard_state_files "OK" "$_mode" "$_cap" "$PD_PMIC_KEY" "active"
    _cycles=$((_cycles + 1))

    if [ "$POWER_DAEMON_ONCE" = "1" ]; then
      # Preserve applied hysteresis state for --once mode (matching battery_guard.py --once).
      PD_RESTORE_ON_EXIT=0
      return 0
    fi
    sleep "$POWER_GUARD_INTERVAL" &
    PD_CHILD_PID=$!
    wait "$PD_CHILD_PID" 2>/dev/null || true
    PD_CHILD_PID=""
  done

  return 0
}

pd_wait_for_boot() {
  if [ "$POWER_DAEMON_SKIP_BOOT_WAIT" = "1" ]; then
    return 0
  fi
  _tries=0
  while [ "$_tries" -lt 60 ]; do
    _bc=$(getprop sys.boot_completed 2>/dev/null) || _bc="1"
    if [ "$_bc" = "1" ]; then
      return 0
    fi
    sleep 2
    _tries=$((_tries + 1))
  done
  return 0
}

pd_main() {
  if ! pd_load_opt_in_config; then
    pd_log "STANDBY_OPT_IN_DISABLED: set DECK_LAB_POWER_PROFILE=1 to enable host power daemon"
    return 0
  fi

  pd_wait_for_boot
  pd_ensure_state_dir "$STATE_DIR" || {
    pd_log "ERROR $PD_ERR"
    return 1
  }

  trap pd_on_signal INT TERM HUP
  trap pd_on_exit EXIT

  _use_python=0
  if [ "$POWER_DAEMON_MODE" = "python" ]; then
    if pd_detect_python; then
      _use_python=1
    else
      pd_log "ERROR POWER_DAEMON_MODE=python requested but no runnable host/chroot python3 found"
      return 1
    fi
  elif [ "$POWER_DAEMON_MODE" = "auto" ]; then
    if pd_detect_python && [ -f "$DECK_ROOT/deck/lab/power_profile/probe.py" ]; then
      _use_python=1
    fi
  fi

  if [ "$_use_python" -eq 1 ]; then
    pd_log "running host power probe via Python ($PD_PY_RUNNER)"
    if ! pd_exec_python "$DECK_ROOT/deck/lab/power_profile/probe.py" \
      --sys-root "$SYS_ROOT" \
      --proc-root "$PROC_ROOT" \
      --manifest-out "$STATE_DIR/capability_manifest.json" >/dev/null 2>&1
    then
      pd_log "ERROR python probe failed"
      return 1
    fi
    pd_write_profile_status_file "OK" "" "true" "host_probe_complete"
    if [ "$POWER_DAEMON_PROBE_ONLY" = "1" ]; then
      return 0
    fi
    PD_RESTORE_ON_EXIT=1
    if [ "$POWER_DAEMON_ONCE" = "1" ]; then
      pd_exec_python "$DECK_ROOT/deck/lab/power_profile/battery_guard.py" \
        --once \
        --sys-root "$SYS_ROOT" \
        --proc-root "$PROC_ROOT" \
        --out-dir "$STATE_DIR" \
        --guard-state-path "$GUARD_STATE_PATH" \
        --low-pct "$POWER_GUARD_LOW_PCT" \
        --high-pct "$POWER_GUARD_HIGH_PCT" \
        --interval "$POWER_GUARD_INTERVAL" >/dev/null 2>&1
      _grc=$?
      if [ "$_grc" -eq 0 ]; then
        PD_RESTORE_ON_EXIT=0
      fi
      return "$_grc"
    else
      pd_exec_python "$DECK_ROOT/deck/lab/power_profile/battery_guard.py" \
        --sys-root "$SYS_ROOT" \
        --proc-root "$PROC_ROOT" \
        --out-dir "$STATE_DIR" \
        --guard-state-path "$GUARD_STATE_PATH" \
        --low-pct "$POWER_GUARD_LOW_PCT" \
        --high-pct "$POWER_GUARD_HIGH_PCT" \
        --interval "$POWER_GUARD_INTERVAL" >/dev/null 2>&1 &
      PD_CHILD_PID=$!
      wait "$PD_CHILD_PID"
      _grc=$?
      PD_CHILD_PID=""
      return "$_grc"
    fi
  fi

  pd_log "running host power probe via POSIX shell fallback"
  pd_shell_probe || return 1
  if [ "$POWER_DAEMON_PROBE_ONLY" = "1" ]; then
    return 0
  fi
  pd_shell_battery_guard
}

if [ "${POWER_DAEMON_LIB_ONLY:-0}" != "1" ]; then
  pd_main "$@"
fi
