#!/system/bin/sh
# sensor_bridge_ctl.sh - Isolated Android-host bind-mount & service helper for sensor_probe.
#
# Mirrors the com.local.wifiscan bind-mount pattern in boot/99-deck.sh without
# modifying boot/99-deck.sh or any production daemon.
#
# Usage (Android root shell on TB-X704V):
#   sh sensor_bridge_ctl.sh mount
#   sh sensor_bridge_ctl.sh start
#   sh sensor_bridge_ctl.sh status
#   sh sensor_bridge_ctl.sh stop
#   sh sensor_bridge_ctl.sh unmount

set -eu

CH="${CH:-/data/local/linux}"
BRIDGE_PKG="${BRIDGE_PKG:-com.local.sensorbridge}"
BRIDGE_SERVICE="${BRIDGE_SERVICE:-$BRIDGE_PKG/.SensorBridgeService}"
BRIDGE_SRC="${BRIDGE_SRC:-/data/data/$BRIDGE_PKG/files}"
BRIDGE_DST="${BRIDGE_DST:-$CH/data/adb/edge-core/sensor_bridge}"
PROC_MOUNTS="${PROC_MOUNTS:-/proc/mounts}"

is_mounted() {
  _target="$1"
  [ -r "$PROC_MOUNTS" ] || return 1
  while IFS=' 	' read -r _src _mnt _rest || [ -n "${_mnt:-}" ]; do
    if [ "${_mnt:-}" = "$_target" ]; then
      return 0
    fi
    _mnt=""
  done < "$PROC_MOUNTS"
  return 1
}

cmd_mount() {
  if [ -L "$BRIDGE_SRC" ]; then
    echo "ERROR: bridge source $BRIDGE_SRC is a symlink" >&2
    return 1
  fi
  if [ -L "$BRIDGE_DST" ]; then
    echo "ERROR: bridge target $BRIDGE_DST is a symlink" >&2
    return 1
  fi
  if is_mounted "$BRIDGE_DST"; then
    echo "already mounted: $BRIDGE_DST"
    return 0
  fi
  mkdir -p "$BRIDGE_SRC" "$BRIDGE_DST"
  chmod 755 "$BRIDGE_SRC"
  mount -o bind "$BRIDGE_SRC" "$BRIDGE_DST"
  echo "mounted: $BRIDGE_SRC -> $BRIDGE_DST"
}

cmd_unmount() {
  if ! is_mounted "$BRIDGE_DST"; then
    echo "not mounted: $BRIDGE_DST"
    return 0
  fi
  umount "$BRIDGE_DST"
  echo "unmounted: $BRIDGE_DST"
}

cmd_start() {
  cmd_mount
  am start-foreground-service -n "$BRIDGE_SERVICE" 2>/dev/null || am startservice -n "$BRIDGE_SERVICE"
}

cmd_stop() {
  am stopservice -n "$BRIDGE_SERVICE"
}

cmd_status() {
  if is_mounted "$BRIDGE_DST"; then
    echo "mount : MOUNTED ($BRIDGE_DST)"
  else
    echo "mount : NOT_MOUNTED ($BRIDGE_DST)"
  fi
  _snap="$BRIDGE_DST/sensor_bridge.json"
  if [ -L "$_snap" ]; then
    echo "file  : INVALID_SYMLINK ($_snap)"
  elif [ -f "$_snap" ]; then
    echo "file  : PRESENT ($_snap)"
  else
    echo "file  : MISSING ($_snap)"
  fi
}

case "${1:-status}" in
  mount) cmd_mount ;;
  unmount) cmd_unmount ;;
  start) cmd_start ;;
  stop) cmd_stop ;;
  status) cmd_status ;;
  *)
    echo "Usage: $0 {mount|unmount|start|stop|status}" >&2
    exit 2
    ;;
esac
