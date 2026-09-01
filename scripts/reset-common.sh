#!/bin/bash
# Shared teardown for both VPN types. Idempotent, always exits 0.
set +e

# A VPN client may have overwritten /etc/resolv.conf — put ours back so the
# container keeps resolving through dnsmasq after the tunnel is gone.
if [ -f /run/resolv.conf.managed ]; then
    cat /run/resolv.conf.managed > /etc/resolv.conf 2>/dev/null
fi

# Stale pid files block a clean proxy restart.
rm -f /run/tinyproxy/tinyproxy.pid /var/run/ppp*.pid 2>/dev/null

exit 0
