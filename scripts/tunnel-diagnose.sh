#!/bin/bash
# Why does the tunnel stall on small traffic? Samples once a second:
#   outer  RTT to the gateway's public IP (bypasses the tunnel)
#   inner  DNS query latency to the corporate resolver (through the tunnel)
#   dns    a UDP query to that resolver
#   ss     retrans / rtt / cwnd / unacked of snx-rs's outer TCP socket
#   tun    rx/tx byte deltas
# plus a headers-only pcap of the outer connection. MANUAL USE ONLY: it adds
# ~3 tiny packets/s of ICMP+DNS; nothing here dials or touches the gateway's
# auth endpoints.
#
#   tunnel-diagnose.sh run [seconds] [outdir]   # default 300 s
#   tunnel-diagnose.sh summary <outdir>
set -u

MODE="${1:-run}"

summary() {
    local csv="$1/samples.csv"
    [ -f "$csv" ] || { echo "no $csv" >&2; exit 1; }
    awk -F, 'NR>1 {
        n++
        if ($2=="LOSS") o++; if ($3=="LOSS") i++; if ($4=="MISS") d++
        if ($5+0>mr) mr=$5+0
        if ($4=="MISS") { dr += $5-pr; dn++ }
        if ($4=="MISS" && $2!="LOSS") dns_only++
        if ($4=="MISS" && $2=="LOSS") both++
        if ($2!="LOSS" && $2+0>omax) omax=$2+0
        if ($3!="LOSS" && $3+0>imax) imax=$3+0
        pr=$5
    } END {
        printf "samples=%d\nouter ping loss=%d (max rtt %.0f ms)\n", n, o, omax
        printf "inner ping loss=%d (max rtt %.0f ms)\n", i, imax
        printf "dns misses=%d\n", d
        printf "  of which outer path ALSO lost: %d\n", both
        printf "  of which outer path was fine : %d  <- tunnel/gateway, not the access path\n", dns_only
        printf "outer-socket retrans counter: max=%d\n", mr
    }' "$csv"
    echo "--- worst stalls (consecutive DNS misses):"
    awk -F, 'NR>1 { if ($4=="MISS") { if (!s) s=$1; c++; last=$1 }
        else if (c) { print s" .. "last"  ("c" s)"; s=""; c=0 } }
        END { if (c) print s" .. "last"  ("c" s)" }' "$csv" | sort -t'(' -k2 -nr | head -8
    if [ -f "$1/outer.pcap" ] && command -v tcpdump >/dev/null; then
        echo "--- pcap packet count: $(tcpdump -nr "$1/outer.pcap" 2>/dev/null | wc -l)"
    fi
}

[ "$MODE" = "summary" ] && { summary "${2:?outdir required}"; exit 0; }

DUR="${2:-300}"
OUT="${3:-/tmp/tunnel-diag}"
IFACE="${CHECKPOINT_VPN_IFACE:-snx-tun}"
GW="$(grep -E '^server-name=' /root/.config/snx-rs/snx-rs.conf | cut -d= -f2)"
RES="${CHECKPOINT_VPN_HEALTH_IP:?CHECKPOINT_VPN_HEALTH_IP required (resolver IP reachable through the tunnel)}"
PROBE="${CHECKPOINT_VPN_HEALTH_DNS:?CHECKPOINT_VPN_HEALTH_DNS required (internal hostname to resolve through the tunnel)}"
PROBE="${PROBE%% *}"
mkdir -p "$OUT"

[ -n "$GW" ] || { echo "no server-name in snx-rs.conf" >&2; exit 1; }

echo "gateway=$GW resolver=$RES duration=${DUR}s out=$OUT"
echo "mtu: $(ip -o link show "$IFACE" | grep -o 'mtu [0-9]*')"

tcpdump -i eth0 -s 128 -w "$OUT/outer.pcap" "host $GW and port 443" >/dev/null 2>&1 &
TD=$!
trap 'kill $TD 2>/dev/null' EXIT

rtt() {  # rtt <host> -> ms or LOSS
    local r
    r="$(ping -n -c1 -W1 "$1" 2>/dev/null | sed -n 's/.*time=\([0-9.]*\).*/\1/p')"
    echo "${r:-LOSS}"
}

echo "ts,outer_ms,inner_ms,dns,retrans,sock_rtt,cwnd,unacked,rx_d,tx_d" > "$OUT/samples.csv"
prev_rx=0; prev_tx=0; end=$((SECONDS + DUR))
while [ "$SECONDS" -lt "$end" ]; do
    ts="$(date +%T)"
    # wait on these pids only — a bare `wait` would also wait for tcpdump
    rtt "$GW" > "$OUT/.o" & p1=$!
    # the resolver drops ICMP, so inner latency = the DNS query's own latency
    (
        t0=$(date +%s%N)
        # dig prints ";; communications error … timed out" on stdout even with
        # +short, so a bare non-empty check calls a timeout a success.
        if timeout 3 dig +time=2 +tries=1 +short "@$RES" "$PROBE" 2>/dev/null \
                | grep -qvE '^;|^$'; then
            echo "$(( ($(date +%s%N) - t0) / 1000000 ))" > "$OUT/.i"; echo OK > "$OUT/.d"
        else
            echo LOSS > "$OUT/.i"; echo MISS > "$OUT/.d"
        fi
    ) & p2=$!
    sock="$(ss -tin dst "$GW:443" 2>/dev/null | tr '\n' ' ')"
    wait "$p1" "$p2"
    retr="$(echo "$sock" | grep -o 'retrans:[0-9]*/[0-9]*' | cut -d/ -f2)"
    srtt="$(echo "$sock" | grep -o ' rtt:[0-9.]*' | cut -d: -f2)"
    cwnd="$(echo "$sock" | grep -o 'cwnd:[0-9]*' | cut -d: -f2)"
    unack="$(echo "$sock" | grep -o 'unacked:[0-9]*' | cut -d: -f2)"
    read -r rx tx < <(awk -v i="$IFACE:" '$1==i {print $2, $10}' /proc/net/dev)
    [ "$prev_rx" -eq 0 ] && { prev_rx=$rx; prev_tx=$tx; }
    echo "$ts,$(cat "$OUT/.o"),$(cat "$OUT/.i"),$(cat "$OUT/.d"),${retr:-0},${srtt:-},${cwnd:-},${unack:-0},$((rx-prev_rx)),$((tx-prev_tx))" >> "$OUT/samples.csv"
    prev_rx=$rx; prev_tx=$tx
    sleep 1
done

kill "$TD" 2>/dev/null; wait "$TD" 2>/dev/null
rm -f "$OUT"/.o "$OUT"/.i "$OUT"/.d
echo "done: $OUT/samples.csv"
summary "$OUT"
