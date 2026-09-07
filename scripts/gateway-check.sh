#!/bin/bash
# Is the VPN gateway accepting TCP right now?
#
# MANUAL USE ONLY — nothing calls this automatically, and nothing should. The
# gateway's DDoS protection counts connection attempts per source IP, so an
# automated probe (or a reconnect loop) is what gets you blocked. Run it by
# hand when you want to know whether a block has lifted.
#
#   gateway-check.sh           # uses the configured server
#   gateway-check.sh host port
set +e

HOST="${1:-${CHECKPOINT_VPN_SERVER:-${FORTI_VPN_HOST:-}}}"
PORT="${2:-${CHECKPOINT_VPN_PORT:-${FORTI_VPN_PORT:-443}}}"
TIMEOUT="${GATEWAY_CHECK_TIMEOUT:-8}"

if [ -z "$HOST" ]; then
    echo "[gateway] no server configured — skipping reachability check"
    exit 0
fi

if timeout "$TIMEOUT" bash -c "echo > /dev/tcp/${HOST}/${PORT}" 2>/dev/null; then
    echo "[gateway] ${HOST}:${PORT} is accepting connections"
    exit 0
fi

echo "[gateway] ${HOST}:${PORT} did not accept a connection within ${TIMEOUT}s"
exit 1
