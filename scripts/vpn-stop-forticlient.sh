#!/bin/bash
set +e
pkill -TERM -f openfortivpn
for _ in $(seq 1 5); do
    pgrep -f openfortivpn >/dev/null || break
    sleep 1
done
pkill -KILL -f openfortivpn
/opt/vpn/dns-overlay.sh clear
exit 0
