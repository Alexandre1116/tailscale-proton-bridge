#!/bin/sh
# Tailscale device for the Web UI: its own tailnet IP, separate from the exit nodes.
set -eu
if [ "${WEBUI_TAILNET_ENABLED:-1}" = 0 ]; then
  echo "The Web UI tailnet address is switched off (WEBUI_TAILNET_ENABLED=0)."
  exec sleep infinity
fi
SOCK=/run/webui-ts/tailscaled.sock
mkdir -p /run/webui-ts /var/lib/tailscale
rm -f "$SOCK"
tailscaled --tun=userspace-networking --state=/var/lib/tailscale/tailscaled.state --socket="$SOCK" &
TSD=$!
trap 'kill $TSD 2>/dev/null; wait $TSD 2>/dev/null; exit 0' TERM INT
for _ in $(seq 1 30); do [ -S "$SOCK" ] && break; sleep 1; done
chmod 666 "$SOCK"
(
  while :; do
    if tailscale --socket="$SOCK" up --hostname="${TS_HOSTNAME:-vpn-tailscale-vpn-bridge-webui}" --accept-dns=false --timeout=0 ${TS_AUTHKEY:+--auth-key="$TS_AUTHKEY"}; then
      tailscale --socket="$SOCK" serve --bg --tcp=80 "tcp://${WEBUI_TARGET:-webui:8080}" >/dev/null 2>&1 || true
      break
    fi
    sleep 5
  done
) &
wait $TSD
