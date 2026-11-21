#!/bin/bash
# DNS health probe with rounds. Health probes go DIRECTLY to the corporate
# resolver (through the tunnel), bypassing dnsmasq — an answer is the proof
# that the tunnel carries traffic.
#
# Why rounds: UDP/DNS through the tunnel blips in bursts for the first
# minutes after (re)connect — measured 2026-11-19: ~5 misses out of 18 at
# 5 s spacing after a primed dial, clustered, gone within minutes. The
# health loop stops proxies on the SECOND consecutive miss (fail-closed);
# under the old first-miss policy a single dropped UDP query meant a 30 s
# proxy blackout. One round of nslookup is
# already 2 queries (-retry=1); ${DNS_PROBE_ROUNDS:-3} rounds with 1 s gaps
# means the probe only reports failure after ~6 queries spread over ~20 s —
# real trouble still fails, blips don't.
#
# Budget: worst case ~23 s < the health loop's interval-1 timeout (29 s).
# The link gate caps each probe at 10 s but re-runs it every 2 s for 60 s,
# so the cap only trims an already-failing round.
name="$1"
resolver="$2"
rounds="${3:-${DNS_PROBE_ROUNDS:-3}}"

if [ -z "$name" ] || [ -z "$resolver" ]; then
    echo "usage: dns-probe.sh <name> <resolver> [rounds]" >&2
    exit 2
fi

i=1
while [ "$i" -le "$rounds" ]; do
    if nslookup -timeout=3 -retry=1 "$name" "$resolver" >/dev/null 2>&1; then
        [ "$i" -gt 1 ] && echo "[dns-probe] ok on round $i/$rounds"
        exit 0
    fi
    i=$((i + 1))
    [ "$i" -le "$rounds" ] && sleep 1
done

# UDP rounds all missed. On a BUSY tunnel (measured 2026-11-19: probe misses
# exactly while snx-tun rx bursts at 100 KB–3.4 MB per 5 s, interface and
# daemon healthy throughout) UDP drops first and TCP squeaks through the
# queue. Distinguish congestion from death before declaring the tunnel down:
# one DNS-over-TCP query, then a bare TCP connect. Only failure of ALL of
# these means the path is really gone.
if dig +tcp +time=2 +tries=1 "@${resolver}" "$name" >/dev/null 2>&1; then
    echo "[dns-probe] ok on TCP fallback (UDP starved under load)"
    exit 0
fi
if timeout 4 bash -c "echo > /dev/tcp/${resolver}/53" 2>/dev/null; then
    echo "[dns-probe] ok on TCP connect fallback (no DNS answer even over TCP)"
    exit 0
fi

echo "[dns-probe] FAIL: $name @$resolver after $rounds UDP rounds + TCP fallback" >&2
exit 1
