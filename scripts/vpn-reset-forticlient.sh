#!/bin/bash
# Return the link to a clean state. Idempotent — safe to run when nothing is up.
set +e

IFACE="${FORTI_VPN_IFACE:-ppp0}"

echo "[reset] terminating openfortivpn"
pkill -TERM -x openfortivpn 2>/dev/null
for _ in $(seq 1 10); do
    pgrep -x openfortivpn >/dev/null || break
    sleep 1
done
pkill -KILL -x openfortivpn 2>/dev/null

# openfortivpn drives pppd; a stranded pppd keeps ppp0 alive.
pkill -TERM pppd 2>/dev/null
sleep 1
pkill -KILL pppd 2>/dev/null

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
rm -f /var/run/ppp*.pid 2>/dev/null
/opt/vpn/reset-common.sh

echo "[reset] link clean"
exit 0
