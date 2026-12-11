#!/bin/bash
# Return the link to a clean state (docs/state-machine.md §3). Idempotent.
#
#   vpn-reset-checkpoint.sh            full disconnect procedure (stop path)
#   vpn-reset-checkpoint.sh --if-dirty pre-connect check: skip the disconnect
#                                      when the daemon is alive and no tunnel
#                                      exists (DISCONNECTED/FAILED are clean by
#                                      construction); otherwise run it in full
#
# Exit 0 = clean link and a live daemon; 1 = the daemon could not be restarted.
set +e

IFACE="${CHECKPOINT_VPN_IFACE:-snx-tun}"

if [ "$1" = "--if-dirty" ] \
    && /opt/vpn/snx-daemon.sh status >/dev/null \
    && ! ip link show "$IFACE" &>/dev/null; then
    echo "[reset] daemon ready, no tunnel — nothing to clear"
    exit 0
fi

/opt/vpn/checkpoint-session-clear.sh
RC=$?

# Local cleanup — no gateway contact from here down.
if ip link show "$IFACE" &>/dev/null; then
    echo "[reset] $IFACE still present — removing"
    ip link set "$IFACE" down 2>/dev/null
    ip link delete "$IFACE" 2>/dev/null
fi

ip route flush dev "$IFACE" 2>/dev/null

/opt/vpn/dns-overlay.sh clear
/opt/vpn/reset-common.sh

if [ "$RC" -ne 0 ]; then
    echo "[reset] link clean, but the snx-rs daemon is NOT running"
    exit 1
fi
echo "[reset] link clean"
exit 0
