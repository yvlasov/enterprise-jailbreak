#!/bin/bash
# Return the link to a clean state. Idempotent — safe to run when nothing is up.
# ProcWatch runs this before EVERY start, immediately ahead of the dial.
set +e

IFACE="${CHECKPOINT_VPN_IFACE:-snx-tun}"

# Every snxctl call is a gateway round-trip — status AND disconnect both issue
# an HTTPS request, so a polling loop multiplies contact with a gateway that
# rate-limits. This path makes at most TWO calls:
#
#   1. status     — the daemon's own verdict. A device check is not enough: it
#                   can sit in "Connecting in progress" with no interface, and
#                   the next dial would inherit that state.
#   2. disconnect — only when something is actually up, and only once. Its own
#                   output confirms the result, so nothing is polled.
#
# Idle is the common case and costs exactly one call. If the gateway cannot
# answer, we do local cleanup and touch nothing remote — treating that as
# "probably connected" would disconnect and poll on every start while the
# gateway is down, which is what gets a source IP blocked in the first place.
snx()               { timeout 20 snxctl "$1" 2>&1; }
says_disconnected() { grep -qE '^[[:space:]]*Disconnected[[:space:]]*$' <<< "$1"; }
is_active()         { grep -qE 'Connected since|Connecting in progress' <<< "$1"; }

STATE="$(snx status)"

if says_disconnected "$STATE"; then
    echo "[reset] daemon reports Disconnected — nothing to tear down"
elif ! is_active "$STATE"; then
    echo "[reset] daemon state unknown (gateway unreachable?) — local cleanup only"
else
    echo "[reset] active or pending session — disconnecting"
    OUT="$(snx disconnect)"
    if says_disconnected "$OUT"; then
        echo "[reset] confirmed Disconnected"
        # Let the gateway finish releasing the session before a redial.
        sleep 3
    else
        echo "[reset] WARNING: disconnect did not confirm — continuing with local cleanup" >&2
        printf '%s\n' "$OUT" | sed 's/^/[reset]   /' >&2
    fi
fi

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
