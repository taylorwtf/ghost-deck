#!/system/bin/sh
# sensor_bridge_ctl.sh - Isolated Android-host service helper for sensor_probe.
#
# Starts, stops, and probes com.local.sensorbridge (.SensorBridgeService), which
# serves bounded UTF-8 JSON snapshots over an abstract Unix domain socket
# (@ghostdeck.sensorbridge.v1) with zero bind mounts or /data/data file writes.
#
# Usage (Android root shell on TB-X704V):
#   sh sensor_bridge_ctl.sh start
#   sh sensor_bridge_ctl.sh stop
#   sh sensor_bridge_ctl.sh status
#   sh sensor_bridge_ctl.sh probe

set -eu

BRIDGE_PKG="${BRIDGE_PKG:-com.local.sensorbridge}"
BRIDGE_SERVICE="${BRIDGE_SERVICE:-$BRIDGE_PKG/.SensorBridgeService}"
BRIDGE_SOCKET="${BRIDGE_SOCKET:-ghostdeck.sensorbridge.v1}"
PROC_NET_UNIX="${PROC_NET_UNIX:-/proc/net/unix}"

# Strip optional leading '@' from BRIDGE_SOCKET so callers may pass either form.
BRIDGE_SOCKET="${BRIDGE_SOCKET#@}"

is_socket_listening() {
  _target="@$BRIDGE_SOCKET"
  [ -r "$PROC_NET_UNIX" ] || return 1
  while IFS= read -r _line || [ -n "$_line" ]; do
    case "$_line" in
      *" $_target"|*"	$_target")
        return 0
        ;;
    esac
  done < "$PROC_NET_UNIX"
  return 1
}

cmd_start() {
  am start-foreground-service -n "$BRIDGE_SERVICE" 2>/dev/null || am startservice -n "$BRIDGE_SERVICE"
}

cmd_stop() {
  am stopservice -n "$BRIDGE_SERVICE"
}

cmd_status() {
  echo "service: $BRIDGE_SERVICE"
  if is_socket_listening; then
    echo "socket : LISTENING (@$BRIDGE_SOCKET)"
  else
    echo "socket : ABSENT (@$BRIDGE_SOCKET)"
  fi
}

cmd_probe() {
  if is_socket_listening; then
    echo "socket : LISTENING (@$BRIDGE_SOCKET)"
    return 0
  fi
  echo "socket : ABSENT (@$BRIDGE_SOCKET)"
  return 1
}

case "${1:-status}" in
  start) cmd_start ;;
  stop) cmd_stop ;;
  status) cmd_status ;;
  probe) cmd_probe ;;
  *)
    echo "Usage: $0 {start|stop|status|probe}" >&2
    exit 2
    ;;
esac
