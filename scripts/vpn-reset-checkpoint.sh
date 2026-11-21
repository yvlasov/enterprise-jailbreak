#!/bin/bash
# Return the link to a clean state. Idempotent — safe to run when nothing is up.
# ProcWatch runs this before EVERY start, immediately ahead of the dial.
set +e

IFACE="${CHECKPOINT_VPN_IFACE:-snx-tun}"

# One ladder does the whole session teardown: a best-effort `snxctl disconnect`
# (at most ONE gateway round-trip), and a LOCAL daemon restart when the daemon
# is too stuck to answer it. The old status-first design cost two gateway
# calls on the retry path and could never recover a stuck daemon at all —
# it just waited for `snxctl disconnect` to hang against a dead IPC.
/opt/vpn/checkpoint-session-clear.sh

# Local cleanup — no gateway contact from here down.
if ip link show "$IFACE" &>/dev/null; then
    echo "[reset] $IFACE still present — removing"
    ip link set "$IFACE" down 2>/dev/null
    ip link delete "$IFACE" 2>/dev/null
fi

ip route flush dev "$IFACE" 2>/dev/null

/opt/vpn/dns-overlay.sh clear
/opt/vpn/reset-common.sh

echo "[reset] link clean"
exit 0
