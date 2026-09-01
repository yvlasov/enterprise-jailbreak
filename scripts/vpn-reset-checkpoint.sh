#!/bin/bash
# Return the link to a clean state. Idempotent — safe to run when nothing is up.
set +e

IFACE="${CHECKPOINT_VPN_IFACE:-snx-tun}"

echo "[reset] disconnecting snx"
snxctl disconnect >/dev/null 2>&1

for _ in $(seq 1 10); do
    ip link show "$IFACE" &>/dev/null || break
    sleep 1
done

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
